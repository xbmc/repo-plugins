"""Solving the ``n`` parameter.

Every googlevideo URL carries an ``n`` the player mints scrambled and the page
rewrites before fetching. Measured on a URL known to be served: rotating one
character of ``n`` turns 15,010,219 bytes into an empty-bodied 403, and
dropping it does the same. So it has to be computed.

The transform is in the player, but only in some builds of it. The two the
page points at hide it behind an opcode VM; the two ``tce`` builds of the same
release still contain it as an ordinary function, reached through the value
handed to ``set("n", ...)``:

    a.D&&(eO(a),b=a.j.n||null)&&(b=Yma(b),a.set("n",b))

It also opens with a guard on a sentinel global::

    if(typeof Xma==="undefined")return a;

where ``Xma`` is a bare number declared elsewhere in the player. Without it the
function returns its input untouched -- no error and no clue, which is a far
worse failure than an exception, because the URL then looks transformed and is
not. Both are carried into the program we run.

Running it needs a real JavaScript engine. The vendored yt-dlp interpreter in
jsinterp.py cannot: it stops on an unbraced ``if`` body and again on ``typeof``,
and patching past those two only reached the transform's own catch block.
That matches yt-dlp's own conclusion -- as of 2026.8 every YouTube n-challenge
provider it ships shells out to deno, node, bun or quickjs, and nothing
pure-Python remains. jsinterp stays because it is sound for the simpler
signature work, but it is not on this path.

Verified end to end before being wired in: on player 06ab6907, the captured
``UQpyO2dm0XQSunbyNa`` transforms to ``ygW6YjigTA7D-Q``, which is byte for byte
what the browser sent.

Player 05692067 (2026-12) has no ``set("n", ...)`` to find: its strings are in
one table and the transform is a branch of a dispatcher. For a player like
that, solve() hands over to player_vm, which runs the player's own code under
the vendored js2py rather than extracting anything. See player_vm.py and the
protocol notes.
"""

import json
import os
import re

from . import kodiutils

class NsigError(Exception):
    """The transform could not be found, or could not be run."""


CACHE_FILE = "nsig_cache.json"
VARIANTS_FILE = "player_variants.json"

# Engines worth looking for, best first. deno and bun need no package manager
# and run from a single binary, which matters on LibreELEC where there is no
# package manager at all.
# Keep the solved values, not just the player: n is per-URL, but a playback
# session reuses the same one across every segment request.
_MEMO = {}

# The page names its player build; the JS is served from the same host.
_PAGE_JS_URL = re.compile(r'"jsUrl"\s*:\s*"([^"]+base\.js)"')

# How the player reaches the n transform. Several shapes, because players in
# the wild disagree: n is read via .get("n") or via a variable built from
# String.fromCharCode(110), and the transform is either named outright or
# picked out of an array of candidates.
#
# Compiled here at import rather than at the point of use. The first version of
# this was assembled by hand into one alternation and never compiled -- it was
# malformed, and the failure surfaced on a user's machine as "unbalanced
# parenthesis at position 159" rather than on the machine that wrote it.
_N_FUNC_PATTERNS = tuple(re.compile(p) for p in (
    r'\.get\("n"\)\)&&\(b=(?P<nfunc>[a-zA-Z0-9_$]+)(?:\[(?P<idx>\d+)\])?\(',
    r'b=String\.fromCharCode\(110\),c=a\.get\(b\)\)&&\(c='
    r'(?P<nfunc>[a-zA-Z0-9_$]+)(?:\[(?P<idx>\d+)\])?\(',
    r'(?P<var>[a-zA-Z0-9_$.]+)&&\(b="nn"\[\+(?P=var)\][^)]*\),c='
    r'(?P<nfunc>[a-zA-Z0-9_$]+)(?:\[(?P<idx>\d+)\])?\(',
    r'\.set\("n",(?P<nfunc>[a-zA-Z0-9_$]+)(?:\[(?P<idx>\d+)\])?\(',
))

# Where n is touched at all, plus the landmarks the transform is known by.
# Only used to report what a player actually looks like when no pattern
# matches, so the next pattern is written from the player rather than from
# memory. The es6 build defeated every pattern and its report showed a single
# .get("n") belonging to a url-rewriting helper -- useful, but it would have
# been more useful still to know which of these landmarks were present.
_N_SITES = tuple(re.compile(p) for p in (
    r'\.get\("n"\)',
    r'String\.fromCharCode\(110\)',
    r'"nn"\[',
    r'\.set\("n",',
    # The transform's own fingerprints: it catches its errors and returns a
    # string starting "enhanced_except_", and it works on a split string.
    r'enhanced_except',
    r'String\.prototype\.split\.call',
    r'\.split\(""\)',
))


def describe_sites(js, width=220, limit=2):
    """What the player looks like around the places it touches n.

    Reports every landmark, present or absent: knowing that
    ``String.fromCharCode(110)`` appears nowhere is as informative as seeing
    where it does, and a report listing only what matched hides that.
    """
    lines = []
    for pattern in _N_SITES:
        found = list(pattern.finditer(js))
        if not found:
            lines.append("  %-28s absent" % pattern.pattern)
            continue
        lines.append("  %-28s %d occurrence(s)"
                     % (pattern.pattern, len(found)))
        for match in found[:limit]:
            start = max(0, match.start() - width // 3)
            lines.append("      %s" % js[start:start + width])
    return "\n".join(lines)


# A transform that scrambles a string almost always splits it into characters
# and joins it back, so a function containing both is a candidate whatever it
# is called. This is how the transform gets found in a player that carries none
# of the landmarks above -- the YouTube TV player has no enhanced_except, no
# String.prototype.split.call, no fromCharCode(110) and no .set("n", anywhere
# in either of its builds.
_JOIN = re.compile(r'\.join\(\s*(""|\'\')\s*\)')
_FUNC_HEAD = re.compile(
    r'(?:(?P<assigned>[\w$.]+)\s*=\s*function\s*\(\s*(?P<arg1>\w+)\s*\)'
    r'|function\s+(?P<named>[\w$]+)\s*\(\s*(?P<arg2>\w+)\s*\))\s*\{')


def describe_candidates(js, look_back=1600, width=260, limit=12):
    """Functions that split a string apart and join it back together.

    Reported so a pattern can be written from the player at hand rather than
    from the shapes older players happened to use.
    """
    seen, lines = set(), []
    for join in _JOIN.finditer(js):
        window = js[max(0, join.start() - look_back):join.start()]
        heads = list(_FUNC_HEAD.finditer(window))
        if not heads:
            continue
        head = heads[-1]
        name = head.group("assigned") or head.group("named")
        if not name or name in seen:
            continue
        seen.add(name)
        start = max(0, join.start() - look_back) + head.start()
        lines.append("  %-14s %s" % (name, js[start:start + width]))
        if len(lines) >= limit:
            break
    return "\n".join(lines) or "  nothing splits and rejoins a string here"


# How the tce builds reach the transform:
#
#     a.D&&(eO(a),b=a.j.n||null)&&(b=Yma(b),a.set("n",b))
#
# The name is whatever is applied to n immediately before set("n", ...), and
# that is the only shape that has ever actually matched a YouTube TV player.
_SET_N_CALL = re.compile(
    r'(?P<nfunc>[\w$]+)\(\s*(?P<arg>[\w$]+)\s*\)\s*,\s*'
    r'[\w$.]+\.set\("n"\s*,\s*(?P=arg)\s*\)')

# The transform refuses to work unless a sentinel global exists:
#
#     if(typeof Xma==="undefined")return a;
#
# Xma is a bare number declared elsewhere in the player. Miss it and the
# function returns its input untouched -- no error, no clue, and a url that
# looks transformed but is not. Node reproduced exactly that until the global
# was supplied, so the sentinel is carried with the function.
_SENTINEL = re.compile(r'typeof\s+([\w$]+)\s*===?\s*"undefined"')


def _regex_allowed(js, index):
    """Whether a '/' at this position starts a regex rather than a division."""
    j = index - 1
    while j >= 0 and js[j] in " \t\n":
        j -= 1
    if j < 0:
        return True
    if js[j] in "(,=:[!&|?{};+-*%~^<>":
        return True
    for word in ("return", "typeof", "case", "in", "of", "new", "delete", "void"):
        if js[max(0, j - len(word) + 1):j + 1] == word:
            return True
    return False


def slice_function(js, name):
    """Cut a named function out of minified JavaScript, braces balanced.

    Counting braces naively runs past the end, because a brace inside a string,
    a regex literal or a comment is not a brace -- a first attempt overshot by
    16 KB into unrelated code. This skips all three.
    """
    # Not \b: a name may start with $, which is not a word character, so
    # \b$M never matches. Nor may a property of the same name match.
    match = re.search(r'(?<![\w$.])%s\s*=\s*function\s*\(([^)]*)\)\s*\{'
                      % re.escape(name), js)
    if not match:
        match = re.search(r'\bfunction\s+%s\s*\(([^)]*)\)\s*\{'
                          % re.escape(name), js)
    if not match:
        raise NsigError("no function named %s in the player" % name)
    args = [a.strip() for a in match.group(1).split(",") if a.strip()]
    start = js.index("{", match.end() - 1)
    depth, k = 0, start
    while k < len(js):
        char = js[k]
        if char in "\"'`":
            quote, k = char, k + 1
            while k < len(js):
                if js[k] == "\\":
                    k += 2
                    continue
                if js[k] == quote:
                    break
                k += 1
        elif char == "/" and js[k + 1:k + 2] == "/":
            k = js.find("\n", k)
            if k < 0:
                break
        elif char == "/" and js[k + 1:k + 2] == "*":
            k = js.index("*/", k) + 1
        elif char == "/" and _regex_allowed(js, k):
            k += 1
            while k < len(js):
                if js[k] == "\\":
                    k += 2
                    continue
                if js[k] == "[":
                    while k < len(js) and js[k] != "]":
                        k += 2 if js[k] == "\\" else 1
                elif js[k] == "/":
                    break
                k += 1
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return args, js[start + 1:k]
        k += 1
    raise NsigError("unbalanced braces reading %s" % name)


def build_program(js, value):
    """A standalone script that applies the player's n transform to one value.

    Self-contained on purpose: the transform plus the sentinel globals it
    checks for, and nothing else of the player. Two and a half megabytes of
    YouTube do not need to be evaluated to rewrite one query parameter.
    """
    match = _SET_N_CALL.search(js)
    if not match:
        raise NsigError("no set(\"n\", ...) call found in the player")
    name = match.group("nfunc")
    args, body = slice_function(js, name)

    preamble = []
    for sentinel in dict.fromkeys(_SENTINEL.findall(body)):
        declaration = re.search(
            r'var\s+%s\s*=\s*(-?[\d.]+|"[^"]*")\s*[;,]' % re.escape(sentinel), js)
        if declaration:
            preamble.append(declaration.group(0).rstrip(",") .rstrip(";") + ";")
    return name, "%s\nfunction %s(%s){%s}\nvar __r=%s(%s);" % (
        "\n".join(preamble), name, ",".join(args), body,
        name, json.dumps(value))


def _reimported_solve(js, value):
    """Solve again with freshly imported modules.

    Dropping the torn-down modules from sys.modules and importing them
    again gives the interpreter its functions back. Cheaper than the
    the only other option, and it costs nothing when the modules were
    fine, because this only runs when a bail has already happened.
    """
    import sys as _sys
    package = __name__.rsplit(".", 1)[0]
    parent = _sys.modules.get(package)
    for module in ("jsinterp", "jsutils", "js2py_fixes", "player_vm"):
        _sys.modules.pop(package + "." + module, None)
        # `from . import js2py_fixes` reads the package's attribute before
        # sys.modules, so without this it hands back the old, torn-down
        # module -- whose "already applied" flag then leaves a fresh js2py
        # uncorrected.
        if parent is not None and hasattr(parent, module):
            delattr(parent, module)
    try:
        name, _program = build_program(js, value)
    except NsigError:
        # A string-table player runs on js2py, which is imported once and
        # kept in sys.modules like any other library -- so it can come back
        # blanked the same way. Drop the whole family and import it again.
        for module in list(_sys.modules):
            if module.split(".")[0] in ("js2py", "pyjsparser"):
                _sys.modules.pop(module, None)
        import importlib
        player_vm = importlib.import_module(package + ".player_vm")
        return player_vm.solve_n(js, value, "")
    from .jsinterp import JSInterpreter
    return JSInterpreter(js).call_function(name, value)


def _solve_with_interpreter(js, name, value):
    from .jsinterp import JSInterpreter
    return JSInterpreter(js).call_function(name, value)


_KEPT = set()


def _keep(js, player_id):
    """Save the player and the program built from it, once per release."""
    if not player_id or player_id in _KEPT:
        return
    _KEPT.add(player_id)
    try:
        import os
        where = kodiutils.profile_dir()
        player = os.path.join(where, "player-%s.js" % player_id)
        if not os.path.exists(player):
            with open(player, "w", encoding="utf-8") as handle:
                handle.write(js)
        try:
            name, program = build_program(js, "0123456789abcdefghij")
        except NsigError:
            # A string-table player: there is no program to build, and the
            # player itself is the evidence worth keeping.
            kodiutils.log("nsig: kept %s (%d bytes)" % (player, len(js)))
            return
        built = os.path.join(where, "nsig-%s.js" % player_id)
        with open(built, "w", encoding="utf-8") as handle:
            handle.write(program)
        kodiutils.log("nsig: kept %s (%d bytes) and %s (%s(), %d bytes)"
                      % (player, len(js), built, name, len(program)))
    except Exception as exc:
        kodiutils.log("nsig: could not keep the player for %s: %s"
                      % (player_id, exc))


_DATE_LITERAL = re.compile(r'new Date\("([^"]+)"\)')
_DATES_SAID = [False]


def _plain_index(text):
    """The same index worked out with nothing but datetime.

    A second opinion that shares no code with unified_timestamp, so a log
    showing the two disagreeing says the parse is what differs rather than
    something around it.
    """
    import datetime as dt
    found = re.match(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
                     r"(?:\.(\d+))?([+-])(\d{2}):(\d{2})$", text)
    if not found:
        return "unmatched"
    year, month, day, hour, minute, second = (int(found.group(i))
                                              for i in range(1, 7))
    sign = -1 if found.group(8) == "-" else 1
    offset = dt.timedelta(hours=int(found.group(9)),
                          minutes=int(found.group(10))) * sign
    when = dt.datetime(year, month, day, hour, minute, second) - offset
    return int((when - dt.datetime(1970, 1, 1)).total_seconds())


def _emptied_modules():
    """Helpers that have stopped being callable, named.

    Kodi runs each plugin invocation as a script and tears its modules down
    when it ends, and CPython's teardown blanks a module's globals. What
    this add-on still holds afterwards -- it keeps a local HTTP server for
    the SABR bridge -- is then full of Nones where functions were.

    Probed rather than scanned. The first cut of this walked the add-on's
    own modules looking for None values and found none, because the blanked
    globals were in the standard library the parse reaches for, not here:
    a device reported every date raising "'NoneType' object is not
    callable" while this said nothing was wrong. Calling the things that
    matter and seeing which fail cannot miss that way.
    """
    gone = []
    try:
        import calendar
        calendar.timegm((1970, 1, 1, 0, 0, 0, 0, 1, 0))
    except Exception as exc:
        gone.append("calendar.timegm (%s)" % type(exc).__name__)
    try:
        import email.utils
        email.utils.parsedate_tz("1 Jan 1970 00:00:00 +0000")
    except Exception as exc:
        gone.append("email.utils.parsedate_tz (%s)" % type(exc).__name__)
    try:
        import contextlib
        with contextlib.suppress(ValueError):
            pass
    except Exception as exc:
        gone.append("contextlib.suppress (%s)" % type(exc).__name__)
    try:
        import datetime as _dt
        _dt.datetime.strptime("1970-01-01", "%Y-%m-%d")
    except Exception as exc:
        gone.append("datetime.strptime (%s)" % type(exc).__name__)
    return gone


def _report_dates(js):
    """What every ``new Date("...")`` in the transform works out to, once.

    The transform is a pure function of its input -- no clock, no random,
    no browser -- and it computes exactly the same answer on every machine
    that was tried: all eight values a real Android box got wrong solve
    correctly on a desktop, against a byte-identical player and a
    byte-identical sliced program, at every Python from 3.10 to 3.13.

    The one construct in it that leaves plain arithmetic is this one. The
    player hides array indices behind dates with fractional-hour offsets --
    ``new Date("1969-12-31T17:30:49.000-06:30")/1E3`` is 49 -- so an index
    is an ISO-8601 parse, and a parse is the only thing here that a
    platform can disagree about. An index that comes out different reads a
    different slot, which throws, which is the bail being seen.

    Every date is caught on its own. The first cut of this wrapped the
    whole loop in one try and a single failure -- "'NoneType' object is not
    callable", on a device, from somewhere inside the parse -- threw away
    the report entirely, which is the one outcome that teaches nothing.
    """
    if _DATES_SAID[0]:
        return
    _DATES_SAID[0] = True
    try:
        import sys as _sys
        kodiutils.log("nsig: python %s" % _sys.version.replace("\n", " "))
    except Exception:
        pass
    try:
        texts = list(dict.fromkeys(_DATE_LITERAL.findall(js)))
    except Exception as exc:
        kodiutils.log("nsig: could not find the dates: %r" % exc)
        return
    for text in texts:
        try:
            from .jsutils import unified_timestamp
            stamp = unified_timestamp(text, False)
            said = "unparsed" if stamp is None else int(stamp)
        except Exception as exc:
            said = "raised %s: %s" % (type(exc).__name__, exc)
        try:
            plain = _plain_index(text)
        except Exception as exc:
            plain = "raised %s: %s" % (type(exc).__name__, exc)
        mark = "" if str(said) == str(plain) else "   <-- DISAGREE"
        kodiutils.log("nsig: date %s -> %s (plain: %s)%s"
                      % (text, said, plain, mark))


def bailed(result, value):
    """Why a transform's answer is not a transform, or "" when it is.

    Two shapes, both of which the player produces without erroring, and
    both of which reach googlevideo as an HTTP 403 with an empty body.

    The first is the input handed straight back. The second is a constant
    followed by the input, which is what a real Android box sent: player
    e937390a returned ``BdHv3wGc_iIzKEBs97-_w8_`` + the whole 19-character
    input on 4 of 6 solves, where every desktop log across the same player
    returned a proper 14-character value on all of them. That prefix is
    identical across runs and across inputs -- it is a global the transform
    falls back to when it decides something is wrong, not a result.

    A real answer never ends with its own input: it is shorter than the
    input and shares no tail with it.
    """
    if result == value:
        return ("returned the input unchanged -- the transform bailed, most "
                "likely a sentinel global it checks for was not carried "
                "across")
    if len(result) > len(value) and result.endswith(value):
        return ("returned a constant and then the input (%s + the input) -- "
                "the transform bailed; googlevideo answers a url carrying "
                "that with an empty-bodied 403"
                % result[:len(result) - len(value)])
    return ""


def solve(js, value, player_id=""):
    """Transform one ``n``.

    Cached per player release and value: ISA asks for many segments and they
    share the value the player minted, so the engine runs once rather than once
    per request.
    """
    key = "%s:%s" % (player_id, value)
    if key in _MEMO:
        return _MEMO[key]
    stored = kodiutils.read_json(CACHE_FILE, default={}) or {}
    if key in stored and not bailed(stored[key], value):
        _MEMO[key] = stored[key]
        return stored[key]
    if key in stored:
        # A bail was being written to disk and read back for the life of the
        # player release, so one bad solve poisoned every play after it. It
        # is dropped rather than trusted, and solving starts again below.
        kodiutils.log("nsig: the cached answer for %s is a bail, not a "
                      "transform -- solving it again" % value)
        stored.pop(key, None)
        kodiutils.write_json(CACHE_FILE, stored)

    # A wrong extraction is indistinguishable from a right one here: the
    # program runs, returns a plausible string, and the server answers the
    # url with an empty-bodied 403. Player e937390a did exactly that, on
    # both the SABR endpoint and the plain file url. So keep the evidence:
    # the player and the program built from it, once per release, named by
    # release, where they can be read afterwards.
    _keep(js, player_id)

    # Python first. The interpreter needed three things it did not have --
    # a brace-less if branch, typeof at all, and typeof binding tighter than
    # === -- and with them it answers the player's own transform exactly:
    # YouTube minted 2YLDnv4vx-5yo8ccc44, the browser sent -AcdKn1WC2CNPg,
    # and so does this, in half a second. That takes a JavaScript runtime
    # off the list of things a box must have to play anything.
    name = ""
    # No JavaScript runtime is ever shelled out to. There was a fallback to
    # node/deno/bun/qjs through subprocess, and it is gone: it could not run
    # where it was most needed -- there is no runtime to find on Android or
    # LibreELEC, which is where the failures it was meant to cover happened.
    runtime = "the built-in interpreter"
    result = ""
    try:
        name, _program = build_program(js, value)
    except NsigError as exc:
        # Player 05692067 (2026-12) on: no set("n", ...) left to find. The
        # strings are in one table and the transform is a branch of a
        # dispatcher, so it is run rather than extracted -- see player_vm.
        name = ""
        kodiutils.log("nsig: %s; running the player's own code instead" % exc)
    try:
        if name:
            result = _solve_with_interpreter(js, name, value)
        else:
            from . import player_vm
            runtime = "js2py"
            name = "player_vm"
            result = player_vm.solve_n(js, value, player_id)
    except Exception as exc:
        kodiutils.log("nsig: %s could not solve it: %s" % (runtime, exc))
        result = ""
    why = bailed(result, value) if result else ""
    if why or (not result and name == "player_vm"):
        kodiutils.log("nsig: %s %s" % (runtime, why or "produced nothing"))
        if name != "player_vm":
            _report_dates(js)
        # The likeliest cause by far, and now the only thing to try. See
        # _emptied_modules: a torn-down module is the difference between
        # the first solve of a session and every one after a playback.
        # The js2py path is retried on fresh modules either way: nothing
        # probed here would show js2py's own globals gone.
        emptied = _emptied_modules()
        if name == "player_vm" and not emptied:
            emptied = ["js2py (not probed; retrying on fresh modules)"]
        if emptied:
            kodiutils.log("nsig: helpers no longer callable -- %s"
                          % ", ".join(emptied))
            try:
                result = _reimported_solve(js, value)
                why = bailed(result, value) if result else "produced nothing"
                kodiutils.log("nsig: after re-importing, %s"
                              % ("still bailed" if why else "it solved"))
            except Exception as exc:
                kodiutils.log("nsig: re-importing did not help: %r" % exc)
    if not result:
        raise NsigError("%s() produced nothing for %s" % (name or "?", value))
    why = bailed(result, value)
    if why:
        # The transform bails silently and without erroring. Treating that
        # as success puts a url that looks transformed and is not in front
        # of the player, and the only symptom is an empty-bodied 403.
        raise NsigError("%s %s" % (name, why))

    kodiutils.log("nsig: %s solved %s -> %s via %s()/%s"
                  % (player_id or "?", value, result, name, runtime))
    _MEMO[key] = result
    stored[key] = result
    kodiutils.write_json(CACHE_FILE, stored)
    return result


# Builds Google publishes for one player id. The page asks for player_es6 and
# that one is an opcode VM, but it is not the only build of the same release:
# the embed player is a sixth of the size, and the tce and tv variants are
# compiled differently again. A build that still names its functions would make
# the transform readable without a JavaScript engine.
PLAYER_VARIANTS = (
    ("tv.youtube.com", "player_es6.vflset/en_US/base.js"),
    ("tv.youtube.com", "player_ias.vflset/en_US/base.js"),
    ("tv.youtube.com", "player_ias_tce.vflset/en_US/base.js"),
    ("tv.youtube.com", "player_es6_tce.vflset/en_US/base.js"),
    ("tv.youtube.com", "tv-player-ias.vflset/tv-player-ias.js"),
    ("tv.youtube.com", "tv-player-es6.vflset/tv-player-es6.js"),
    ("www.youtube.com", "player_embed_es6.vflset/en_US/base.js"),
    ("www.youtube.com", "player_ias.vflset/en_US/base.js"),
    # Small siblings served beside the player. unplugged.js is the only one
    # written for YouTube TV specifically, so it is worth a look even at 11 KB.
    ("tv.youtube.com", "player_es6.vflset/en_US/unplugged.js"),
    ("tv.youtube.com", "player_es6.vflset/en_US/heartbeat.js"),
)


def survey_variants(session, player_id, user_agent):
    """Report which builds of this player exist and what each one shows.

    A landmark count per file, so the answer is which build to read rather than
    a guess about which might be friendlier. Sizes alone would not say: a small
    file that is equally obfuscated is no use, and a large one that still names
    its functions is exactly what is wanted.
    """
    lines = ["player variants for %s:" % player_id]
    for host, path in PLAYER_VARIANTS:
        url = "https://%s/s/player/%s/%s" % (host, player_id, path)
        try:
            # The caller's session, not a fresh requests.get: it carries the
            # connection pool the player js was already fetched over, and a
            # function that takes a session and then ignores it is a function
            # that cannot be tested without going to the network.
            reply = session.get(url, timeout=25,
                                headers={"User-Agent": user_agent})
        except Exception as exc:
            lines.append("  %-46s %s" % (path, exc))
            continue
        if reply.status_code != 200:
            lines.append("  %-46s HTTP %d" % (path, reply.status_code))
            continue
        js = reply.text
        found = [name for name, pattern in (
            ("enhanced_except", "enhanced_except"),
            ("fromCharCode(110)", "String.fromCharCode(110)"),
            ('set("n"', '.set("n",'),
            ("split.call", "String.prototype.split.call"),
        ) if pattern in js]
        lines.append("  %-46s %-9s %8d bytes  %s"
                     % (path, host.split(".")[0], len(js),
                        ", ".join(found) or "no landmarks"))
    return "\n".join(lines)
