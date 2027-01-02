"""Running pieces of YouTube's player under js2py.

Player 05692067 (2026-12) changed how the player is written, and the
extractor in nsig.py could no longer find anything to extract:

- **Every string lives in one table.** ``da='prototype;C;call;...'.split(";")``
  near the top, and code reads ``da[41]`` for "set" and ``da[60]`` for "n".
  There is no ``.set("n",`` left anywhere in any build Google publishes.
- **Most of those reads are keyed.** ``da[e^7030]``, where ``e`` is worked out
  at run time from the function's own arguments.
- **Functions are dispatchers.** ``rr(a,b,c,d){var e=b^a; if(...a...) ...}``
  holds several unrelated routines, and ``a`` picks which one runs. The n
  transform is one branch of one of them, reached through another branch of
  another.

So nothing is sliced out and read any more. The parts that run are *run*:

1. The site where the player rewrites a url's n still has the shape it always
   had, ``(v = url.<x>.<y> || null) && (v = fn(k1, k2, v, url))``. The
   dispatcher's key is ``k2 ^ k1`` (both are the caller's own key xor a
   constant, so the caller's key cancels), and ``a`` is unknown.
2. Each small ``a`` is tried, with a stand-in url whose ``set`` records what
   it is given. The branch that calls ``url.set("n", value)`` is the
   transform. The others throw on the stand-in and are passed over.
3. Definitions are loaded only when the code actually reaches them. js2py
   reports a missing name as a ReferenceError and the definition is added.
   The player's own catch blocks would swallow those and answer with the bail
   string, so loaded code rethrows a ReferenceError instead -- in a complete
   program there is none to rethrow, so this changes nothing once everything
   is loaded.

   A ``finally`` can still hide one. Player 4478f82b's interpreter runs
   ``try{h=ej(...)}catch(m){...}finally{...}``: the ReferenceError for ``ej``
   is rethrown, the finally block runs on the way out, and -- the program
   being half loaded -- throws "'number' is not a function", which is what
   escapes. ``ej`` was never named, never loaded, and every retry failed the
   same way. So when an evaluation fails with anything but a ReferenceError,
   every player-level name the loaded code mentions is loaded at once, and
   it is tried again.

js2py rather than jsinterp because this is real JavaScript now -- comma
calls, ``.call(this, ...)``, labelled blocks, ``typeof`` sentinels, try/catch
-- and js2py is a whole ES5 engine, already vendored and already corrected
until BotGuard's VM runs on it byte for byte as it does on V8
(js2py_fixes.py). The one correction this needed is there too: ``new
Date("...+07:15")``, which is how the transform writes its array indices.
"""

import json
import re

from . import kodiutils


class PlayerVMError(Exception):
    """The player could not be read or run."""


# 'one;two;three'.split(";") -- the player's string table.
_TABLE = re.compile(
    r"""(?<![\w$.])([\w$]+)\s*=\s*('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
    r"""\s*\.split\(\s*(['"])(.)\3\s*\)""", re.S)

# Where the url's n is rewritten:
#   (h=c[da[f^2247]][da[f^2294]]||null)&&(h=rr(f^2194,f^5069,h,c))
_N_SITE = re.compile(
    r"[(,]\s*(?P<v>[\w$]+)\s*=\s*(?P<u>[\w$]+)(?:\[[^\[\]]*\[[^\[\]]*\]\]|"
    r"\[[^\[\]]*\]|\.[\w$]+){1,2}\s*\|\|\s*null\s*\)\s*&&\s*\(\s*(?P=v)\s*="
    r"\s*(?P<fn>[\w$]+)\((?P<args>[^()]*)\)")

# A dispatcher key in a call: f^2194, or a plain 2194.
_KEY = re.compile(r"^\s*(?:([\w$]+)\s*\^\s*)?(\d+)\s*$")

def string_table(js):
    """``(name, literal)`` for the table holding the bail string."""
    best = None
    for found in _TABLE.finditer(js):
        literal = found.group(2)
        if "_w8_" in literal:
            return found.group(1), literal, found.group(4)
        if best is None or len(literal) > len(best[1]):
            best = (found.group(1), literal, found.group(4))
    if best is None:
        raise PlayerVMError("the player has no string table")
    return best


def _top_level_function(js, name):
    """Where ``name=function(`` is defined at the top of the player."""
    pattern = re.compile(r"(?:^|[;\n}])\s*(?:var\s+)?(%s)\s*=\s*function\s*\("
                         % re.escape(name))
    found = pattern.search(js)
    return found.start(1) if found else -1


def _scan_value(js, start):
    """The end of the expression starting at ``start``: the first , or ;
    outside brackets and strings."""
    depth, k = 0, start
    while k < len(js):
        char = js[k]
        if char in "\"'`":
            quote, k = char, k + 1
            while k < len(js) and js[k] != quote:
                k += 2 if js[k] == "\\" else 1
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return k
            depth -= 1
        elif char in ",;" and depth == 0:
            return k
        k += 1
    return k


def definition(js, name, top_level_only=False):
    """JavaScript that defines ``name`` as the player does, or None.

    ``top_level_only`` skips the loose last-resort match, which also finds a
    function's local (``var box=[0]`` inside a body)."""
    from . import nsig
    where = _top_level_function(js, name)
    if where >= 0:
        args, body = nsig.slice_function(js[where:], name)
        return "var %s=function(%s){%s};" % (name, ",".join(args), body)
    # A value. Top-level declarations start a line (`\nvar Kma=2010919896;`);
    # the same name is often a local somewhere else first (`var Ph=b.iB`
    # inside an unrelated function), so those are preferred, and the loose
    # match is only a last resort.
    found = None
    patterns = [r"\n\s*var\s+%s\s*=\s*", r"\n\s*%s\s*=\s*(?!function\b)"]
    if not top_level_only:
        patterns.append(r"(?:\bvar\s+|[,;\n]\s*)%s\s*=\s*")
    for pattern in patterns:
        found = re.search(pattern % re.escape(name), js)
        if found:
            break
    if found:
        end = _scan_value(js, found.end())
        value = js[found.end():end].strip()
        if value:
            return "var %s=%s;" % (name, value)
    return None


# Words a loaded definition mentions that are JavaScript's, not the player's.
_JS_WORDS = {
    "var", "let", "const", "function", "return", "if", "else", "for", "while",
    "do", "break", "continue", "switch", "case", "default", "try", "catch",
    "finally", "throw", "new", "delete", "typeof", "instanceof", "in", "of",
    "void", "this", "null", "true", "false", "undefined", "NaN", "Infinity",
    "Object", "Array", "String", "Number", "Boolean", "Date", "Math", "JSON",
    "RegExp", "Error", "TypeError", "ReferenceError", "RangeError", "Symbol",
    "Map", "Set", "Promise", "parseInt", "parseFloat", "isNaN", "isFinite",
    "escape", "unescape", "decodeURIComponent", "encodeURIComponent",
    "decodeURI", "encodeURI", "arguments", "window", "self", "globalThis",
}


def _rethrowing(code):
    """Let a ReferenceError out of the player's own catch blocks.

    Those blocks answer any error with the bail string, which is how a name
    we had not loaded yet would look: like a transform that ran and bailed.
    """
    return re.sub(r"catch\s*\(\s*([\w$]+)\s*\)\s*\{",
                  r"catch(\1){if(\1 instanceof ReferenceError)throw \1;", code)


class PlayerVM(object):
    """A js2py context holding the parts of one player that have run."""

    def __init__(self, js):
        from . import js2py_fixes
        js2py_fixes.apply()
        import js2py
        self.js = js
        self.context = js2py.EvalJs()
        # The same corrections BotGuard runs with. Without them the
        # transform runs and is wrong: one-argument splice removed nothing
        # in js2py, so every rotate-right in the transform was a no-op, the
        # array drifted, and a later helper was handed its arguments in the
        # wrong order and threw -- which the player catches and answers with
        # its bail string.
        self.context.execute(js2py_fixes.FIXES_JS)
        name, literal, separator = string_table(js)
        self.table_name = name
        self.loaded = []
        self.sources = {}
        self.context.execute("var %s=%s.split(%s);"
                             % (name, literal, json.dumps(separator)))
        self._table = None

    def table(self):
        """The string table as Python strings, for reading keys."""
        if self._table is None:
            self._table = list(self._value(self.table_name).to_list())
        return self._table

    def _value(self, expression):
        """An expression's value, without going through JavaScript's eval.

        EvalJs.eval wraps the expression in eval(...), and js2py's eval finds
        its scope by inspecting the Python stack -- which, after the modules
        have been imported a second time (nsig's fresh-module retry), raised
        KeyError: 'var'. A plain assignment needs no scope lookup.
        """
        self.context.execute("PyJsEvalResult = (%s);" % expression)
        return self.context["PyJsEvalResult"]

    def _load(self, name):
        code = definition(self.js, name)
        if code is None:
            raise PlayerVMError("%s is used but not defined in the player"
                                % name)
        code = _rethrowing(code)
        self.context.execute(code)
        self.loaded.append(name)
        self.sources[name] = code
        # A sentinel is read with typeof, which never throws, so it has to
        # be found by looking: typeof Kma==="undefined" bails silently.
        for sentinel in re.findall(r"typeof\s+([\w$]+)", code):
            if sentinel not in self.loaded and sentinel != name:
                declared = definition(self.js, sentinel)
                if declared and not declared.startswith(
                        "var %s=function" % sentinel):
                    self.context.execute(declared)
                    self.loaded.append(sentinel)

    def _mentioned(self):
        """Player-level names the loaded code refers to and has not loaded."""
        names = set()
        for code in self.sources.values():
            names.update(re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]{1,5})(?![\w$])",
                                    code))
        names -= set(self.loaded) | _JS_WORDS | {self.table_name}
        found = []
        for name in sorted(names):
            if definition(self.js, name, top_level_only=True) is not None:
                found.append(name)
        return found

    def sweep(self):
        """Load every player-level name the loaded code mentions; how many."""
        loaded = 0
        for name in self._mentioned():
            if name in self.loaded:
                continue
            try:
                self._load(name)
                loaded += 1
            except Exception:  # noqa: BLE001 -- one that will not load is skipped
                continue
        return loaded

    def eval(self, expression, rounds=120):
        """Evaluate, loading whatever the evaluation turns out to need."""
        swept = False
        for _ in range(rounds):
            try:
                return self._value(expression)
            except Exception as exc:  # js2py raises JsException
                missing = re.search(r"ReferenceError: ([\w$]+) is not defined",
                                    str(exc))
                if not missing:
                    if swept:
                        raise
                    # A finally block may have thrown over the
                    # ReferenceError that would have named what is missing.
                    swept = True
                    if not self.sweep():
                        raise
                    continue
                name = missing.group(1)
                if name in self.loaded:
                    raise PlayerVMError("%s is loaded and still undefined"
                                        % name)
                self._load(name)
        raise PlayerVMError("still loading definitions after %d rounds"
                            % rounds)


def _keys(args):
    """The dispatcher key from a call's first two arguments."""
    parts = [p.strip() for p in args.split(",")]
    if len(parts) < 4:
        return None
    first, second = _KEY.match(parts[0]), _KEY.match(parts[1])
    if not first or not second or first.group(1) != second.group(1):
        return None
    return int(first.group(2)) ^ int(second.group(2)), parts


def _nested_keys(js, found):
    """The (a, b) to try at an n site one dispatcher deeper.

    Player e03ac44d (2026-12-30) moved the site into a dispatcher of its
    own, and the call there names its branch outright with the key still
    the caller's:

        Ue=function(a,b,c,d){var e=b^a; ...
          (h=c[aa[e^103]][aa[e^44]]||null)&&(h=oe(2,e^4135,h,c)) ...}

    ``e`` is Ue's key, and every call of Ue passes two arguments whose
    caller's key cancels -- ``Ue(e^2498,e^10738,c)``, ``Ue(p^5477,p^5395,c)``,
    ``Ue(12,8252,a.Xh)`` -- so each call gives one ``e``, ``k1 ^ k2``, and
    with it one ``(2, e ^ 4135)`` to try."""
    parts = [p.strip() for p in found.group("args").split(",")]
    if len(parts) < 4:
        return []
    first, second = _KEY.match(parts[0]), _KEY.match(parts[1])
    if not first or not second or first.group(1) or not second.group(1):
        return []
    var, branch, k = second.group(1), int(first.group(2)), int(second.group(2))
    header = re.compile(
        r"(?<![\w$.])([\w$]+)\s*=\s*function\(\s*([\w$]+)\s*,\s*([\w$]+)"
        r"[^)]*\)\s*\{\s*var\s+%s\s*=\s*(?:\3\s*\^\s*\2|\2\s*\^\s*\3)\s*[;,]"
        % re.escape(var))
    enclosing = None
    for enclosing in header.finditer(js, 0, found.start()):
        pass
    if enclosing is None:
        return []
    calls = re.compile(
        r"(?<![\w$.])%s\(\s*(?:([\w$]+)\s*\^\s*)?(\d+)\s*,"
        r"\s*(?:([\w$]+)\s*\^\s*)?(\d+)\s*," % re.escape(enclosing.group(1)))
    pairs = []
    for call in calls.finditer(js):
        if call.group(1) != call.group(3):
            continue    # the caller's key does not cancel
        key = int(call.group(2)) ^ int(call.group(4))
        pair = (branch, key ^ k)
        if pair not in pairs:
            pairs.append(pair)
    return pairs


_PROBE = """(function(){
  var said = [];
  var url = {set: function (k, v) { said.push([k, v]); }};
  try { %s(%d, %d, %s, url); }
  catch (e) { if (e instanceof ReferenceError) throw e; return null; }
  for (var i = 0; i < said.length; i++)
    if (said[i][0] === %s) return said[i][1];
  return null;
})()"""


class NSolver(object):
    """The n transform of one player, found by running it."""

    def __init__(self, js):
        self.vm = PlayerVM(js)
        self.recipe = None

    def _sites(self):
        """(dispatcher, [(a, b), ...]) for each place a url's n is
        rewritten: the arguments to try it with."""
        for found in _N_SITE.finditer(self.vm.js):
            keyed = _keys(found.group("args"))
            if keyed:
                key = keyed[0]
                yield found.group("fn"), "key %d" % key, [
                    (a, a ^ key) for a in range(256)]
                continue
            pairs = _nested_keys(self.vm.js, found)
            if pairs:
                yield found.group("fn"), "branch %d" % pairs[0][0], pairs

    def _find(self, value):
        table = self.vm.table()
        if "n" not in table:
            raise PlayerVMError("the string table has no \"n\"")
        tried = []
        for fn, what, pairs in self._sites():
            tried.append("%s %s" % (fn, what))
            for a, b in pairs:
                result = self.vm.eval(_PROBE % (fn, a, b, json.dumps(value),
                                                json.dumps("n")))
                if result is not None and isinstance(result, str):
                    self.recipe = (fn, a, b)
                    kodiutils.log("nsig: n is %s(%d, %d, value, url) -- "
                                  "loaded %s"
                                  % (fn, a, b, ", ".join(self.vm.loaded)))
                    return result
        raise PlayerVMError("no branch sets n (tried %s)"
                            % (", ".join(tried) or "no site found"))

    def solve(self, value):
        result = self._solve(value)
        # The player's own catch-all answers any error with its bail string,
        # a constant and then the input. When an error was hidden behind a
        # finally block (see the module notes), nothing named what was
        # missing; load what the loaded code mentions and run it again, a
        # few rounds deep, since what is loaded mentions more.
        for _ in range(4):
            if not (isinstance(result, str) and result.endswith(value)
                    and len(result) > len(value)):
                break
            loaded = self.vm.sweep()
            if not loaded:
                break
            kodiutils.log("nsig: the transform bailed; loaded %d more "
                          "definition(s) it mentions and ran it again"
                          % loaded)
            result = self._solve(value)
        return result

    def _solve(self, value):
        if self.recipe is None:
            return self._find(value)
        fn, a, b = self.recipe
        result = self.vm.eval(_PROBE % (fn, a, b, json.dumps(value),
                                        json.dumps("n")))
        if not isinstance(result, str):
            raise PlayerVMError("%s(%d, %d) set no n for %s" % (fn, a, b, value))
        return result


_SOLVERS = {}


def solve_n(js, value, player_id=""):
    """Transform one n value with the player's own code."""
    key = player_id or str(len(js))
    solver = _SOLVERS.get(key)
    if solver is None:
        solver = _SOLVERS[key] = NSolver(js)
    return solver.solve(value)


# -- the url signature ---------------------------------------------------------
#
# The signatureCipher site in 05692067, in the function that turns a format
# into a url:
#
#     if(h.s){var m=l,n=h.sp,p=Ea(9,1545,Fa(25,7487,h.s));m[da[41]](n,Ga(34,6447,p))}
#
# Run separately, Fa(25,7487,x) is decodeURIComponent, Ea(9,1545,x) is the
# scramble, and Ga(34,6447,x) is encodeURIComponent -- the classic
# url.set(sp, encodeURIComponent(descramble(decodeURIComponent(s)))) behind
# dispatchers. The whole expression is evaluated and its answer decoded
# once, so cipher.resolve can encode the bare signature as it always has,
# whatever this player or the next one wraps around the call.

_SIG_SITE = re.compile(r"if\(\s*([\w$]+)\.s\s*\)\s*\{")


def signature_expression(js):
    """The site's expression, with ``__s`` where the scrambled value goes."""
    for found in _SIG_SITE.finditer(js):
        holder = found.group(1)
        body = js[found.end():js.find("}", found.end())]
        uses_s = re.compile(r"(?<![\w$])%s\.s(?![\w$])" % re.escape(holder))
        for assign in re.finditer(r"(?<![\w$.])([\w$]+)\s*=\s*", body):
            end = _scan_value(body, assign.end())
            inner = body[assign.end():end]
            if not uses_s.search(inner):
                continue
            inner = uses_s.sub("__s", inner)
            var = re.compile(r"(?<![\w$.])%s(?![\w$])" % re.escape(assign.group(1)))
            # url[da[41]](sp, ...) here; url.set(sp, ...) in older players.
            outer = re.search(r"(?:\]|\.[\w$]+)\s*\(\s*[\w$.]+\s*,\s*",
                              body[end:])
            if outer:
                start = end + outer.end()
                wrapped = body[start:_scan_value(body, start)]
                if var.search(wrapped):
                    return var.sub(lambda _m: "(%s)" % inner, wrapped)
            return inner
    return None


class SignatureSolver(object):
    """The signature descramble of one player, run rather than read."""

    def __init__(self, js):
        self.expression = signature_expression(js)
        if not self.expression:
            raise PlayerVMError("no signatureCipher site in the player")
        self.vm = PlayerVM(js)
        kodiutils.log("cipher: the signature is %s, run under js2py"
                      % self.expression.replace("__s", "s"))

    def __call__(self, scrambled):
        from urllib.parse import unquote
        result = self.vm.eval("(function(__s){return %s})(%s)"
                              % (self.expression, json.dumps(scrambled)))
        if not isinstance(result, str) or not result:
            raise PlayerVMError("the signature came back as %r" % (result,))
        return unquote(result)


_SIGNERS = {}


def signature_function(js, player_id=""):
    """A callable that descrambles a signature with the player's own code."""
    key = player_id or str(len(js))
    signer = _SIGNERS.get(key)
    if signer is None:
        signer = _SIGNERS[key] = SignatureSolver(js)
    return signer
