"""A SABR conversation, turned into numbered segments.

InputStream Adaptive cannot speak SABR. It fetches an initialisation
segment and then numbered media segments over HTTP, so something has to
stand between the two and turn "give me segment N of itag 148" into a SABR
exchange. This module is that half: the conversation, with no HTTP server
and no manifest, so it can be exercised against a captured response without
Kodi being involved.

What the conversation is, all of it measured rather than assumed:

* A request carries the ustreamer config (field 5), the chosen audio and
  video FormatIds (16 and 17), what we already hold (3, repeated), and the
  StreamerContext (19). See docs/youtube-tv-protocol.md.
* A response is UMP parts. MEDIA_HEADER (20) opens a track's segment and
  names its itag and sequence; MEDIA (21) carries the bytes, prefixed with
  the header id it belongs to; MEDIA_END (22) closes it.
* NEXT_REQUEST_POLICY (35) field 7 must be echoed as StreamerContext field
  3 in the next request, or the session never advances.
* The first media of a track opens with an `ftyp` box, so initialisation
  arrives inline and has to be split off rather than fetched.
* An empty response means "at the live edge, nothing yet" -- not the end.
"""

import threading
import time

from . import kodiutils, mp4, sabr

# One segment's worth, for the duration a BufferedRange claims.
SEGMENT_MS = 5000


def _runs(seen):
    """Unbroken runs of sequence numbers, as (first, last) pairs."""
    runs = []
    for sequence in sorted(seen):
        if runs and sequence == runs[-1][1] + 1:
            runs[-1][1] = sequence
        else:
            runs.append([sequence, sequence])
    return [tuple(run) for run in runs]


def _spacing(seen):
    """One segment's length, from neighbouring start times; the constant
    when no two neighbours are held."""
    steps = sorted(seen[s + 1] - seen[s] for s in seen
                   if s + 1 in seen and seen[s + 1] > seen[s])
    return steps[len(steps) // 2] if steps else SEGMENT_MS


def _describe(seen):
    """Held sequences as runs, e.g. "2166, 2171..2173 (4)"."""
    if not seen:
        return "nothing"
    runs = _runs(seen)
    text = ", ".join("%d..%d" % run if run[0] != run[1] else "%d" % run[0]
                     for run in runs[:6])
    return "%s%s (%d)" % (text, ", ..." if len(runs) > 6 else "", len(seen))
# How long to keep asking when a wanted segment has not arrived yet.
PUMP_LIMIT = 12
# What the server sends when it has nothing: a short body with no media.
EMPTY_BYTES = 512


class SabrError(Exception):
    """The endpoint refused, and said why."""


def split_initialisation(data):
    """(initialisation, media) for an fMP4, split at the first moof.

    A track's first media arrives as ftyp + moov + moof + mdat: the
    initialisation and the first segment in one run of bytes. ISA wants them
    separately, so the boxes are walked rather than the bytes guessed at.
    """
    pos = 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        if kind in (b"moof", b"styp"):
            return data[:pos], data[pos:]
        if size < 8:
            break
        pos += size
    return b"", data


def box_span(data):
    """(bytes accounted for by top-level boxes, count), walking the sizes.

    A fragment can list moof and mdat and still be wrong: box_tree reads
    headers, so a truncated or over-long mdat looks identical to a complete
    one. The declared sizes have to add up to the fragment, and if they do
    not then the bytes are being assembled wrongly -- which is the one
    remaining way to hold the right key, the right IVs and still get
    kDecryptError out of the CDM.
    """
    pos = count = 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        # A size that runs past the buffer is itself the finding: stop and
        # report where it claimed to end, rather than walking into nonsense.
        if size < 8 or pos + size > len(data):
            return (pos + size if size >= 8 else pos), count
        pos += size
        count += 1
    return pos, count


def find_pssh(data):
    """Every pssh box in an initialisation segment, as raw bytes.

    ISA needs init data to open a Widevine session -- given a
    ContentProtection with no pssh under it, ISA 22 refuses with "PSSH init
    data has unexpected size (0)". The DASH manifest the addon used to repair
    carried it, because live streams there have no init segment at all. SABR
    does send
    one, so the question is whether its moov already holds a pssh, and that
    is answered by walking the boxes rather than by assuming either way.
    """
    found = []

    def walk(chunk, depth=0):
        pos = 0
        while pos + 8 <= len(chunk):
            size = int.from_bytes(chunk[pos:pos + 4], "big")
            kind = chunk[pos + 4:pos + 8]
            if size < 8 or pos + size > len(chunk):
                return
            if kind == b"pssh":
                found.append(chunk[pos:pos + size])
            elif kind in (b"moov", b"trak", b"mdia", b"minf", b"stbl") and depth < 4:
                walk(chunk[pos + 8:pos + size], depth + 1)
            pos += size

    walk(data)
    return found


class Session(object):
    """One playback session against one serverAbrStreamingUrl."""

    def __init__(self, url, config, audio, video, client_name, client_id,
                 client_version, post, live=True, po_token=b"",
                 max_height=1080):
        self.url = url
        self.config = config
        # Lists of (itag, lastModified, xtags), not one each. Fields 16 and
        # 17 are the formats the client can play and the server chooses
        # among them: the browser offers two audio and six video in its
        # first request and the response names the pick. A single video
        # format was answered sabr.no_video_selected for all twelve
        # renditions in turn, HD ones included.
        self.audio = list(audio or [])
        self.video = list(video or [])
        self.entries = {entry[0]: entry
                        for entry in self.audio + self.video}
        # itag -> how many fragments to skip past when a segment is asked
        # for. Diagnostic, and it desynchronises the tracks by whatever it
        # skips: the question it answers is whether ISA can decrypt a track
        # at all when it never sees the clear first fragment, and one second
        # of playback answers that. Set by sabr_bridge; see the
        # skip_clear_audio setting.
        # itags whose fragments are re-signalled on the way out: whole-sample
        # encryption rewritten as one explicit subsample per sample. The
        # ciphertext is untouched. See mp4.explicit_subsamples.
        self.respell = set()
        self.respell_said = {}
        # Multiview: several audio tracks -- one per channel in the mosaic --
        # under the same itag, told apart only by xtags. See set_tracks.
        self.track_entries = []
        self.track = 0
        self.track_labels = {}
        self.track_languages = {}
        self._audio_itags = set()
        self._exchange_track = 0
        # Where the next exchange asks the server to send from, when that
        # is not the session's own position: see _segment.
        self._seek = None
        # What ISA was last given for each audio sequence, whichever track
        # it came from: (real itag, sequence) -> (label, bytes). See
        # _stand_in.
        self._heard = {}
        # A multiview mosaic (set by the bridge): see _below_floor.
        self.composite = False
        # Whether the other channels' audio is kept up with the video (see
        # _refresh_others). Off until prime_tracks has run; tests turn
        # ``background`` off to have it happen inline.
        self.keep_tracks = False
        self.background = True
        self._refreshing = False
        self._refresh_said = False
        self.post = post
        self.info = sabr.client_info(client_id, client_version)
        self.client_name = client_name
        # The browser sends one in every request: streamerContext subfield 2
        # of a captured body holds 85 bytes that base64url back to the same
        # shape as the addon's po_token setting. Ours has always sent none,
        # which the endpoint tolerated until it did not -- twelve exchanges
        # in a row answered with an empty-bodied 403.
        self.po_token = po_token or b""

        self.echo = b""
        # MAX_SAFE_INTEGER means "the live edge", which is past the end of a
        # recording. Asked that way, an on-demand title answered with its
        # two initialisation headers and no media at all, over and over,
        # until the session gave up holding nothing -- correctly, since
        # there is nothing after the end.
        self.live = live
        self.position = sabr.LIVE_EDGE if live else 0
        self.started = time.time()
        # itag -> {sequence: start time}, everything held, because the
        # server backfills N-1 after answering the edge with N and a claim
        # that only grows forwards discards it and stalls.
        self.held = {}
        self.initialisation = {}
        self.segments = {}
        # Live only: the lowest sequence whose bytes are still kept, None
        # until the first are let go (see _let_go).
        self._floor = None
        # header id -> (itag, sequence, buffer)
        self._open = {}
        self._announced = set()
        self._boxed = {}
        self._reinit = {}
        # What ClientAbrState field 59 asks for. It was hardcoded to 1080
        # in the request builder and nothing ever passed one, so a licence
        # allowing 2160 still asked for 1080.
        #
        # It is not a way to *choose* a rendition. DASH addresses media by
        # Representation and SABR lets the server choose, and those cannot
        # both be true: a manifest naming nine Representations had ISA fetch
        # itag 224 while the server kept serving 223, so /sabr/segment had
        # no bytes for what ISA asked for, three 503s later ISA reported
        # "No MOOV atom in stream" and disabled the video track. Narrowing
        # fields 16 and 17 to the wanted itag instead is answered
        # sabr.no_video_selected. One Representation per track it is.
        self.wanted_height = max_height
        # ClientAbrState 16 and 21: the height being asked for, as opposed
        # to 59 which is the ceiling. Naming it is what makes the endpoint
        # serve it -- see sabr.client_abr_state.
        self.target_height = 0
        # ISA reads audio and video on separate threads and both drive this
        # one session. Two fetches at once interleave their MEDIA parts
        # through the same _open map and the same echo, so a segment can be
        # assembled from two responses or lost entirely -- which is what
        # "gave up waiting for 3 of 150" looked like from the outside.
        self._lock = threading.Lock()
        # Which track the next exchange offers. Not the exchange lock: that
        # one is held for as long as an exchange waits at the live edge --
        # five seconds for the next video segment -- and a switch whose
        # first segment is a stand-in needs no exchange at all. Taking the
        # exchange lock to switch made it wait anyway: on 2026-12-07 every
        # switch was answered the moment a "385 ... after 2 not yet" ended,
        # 0.8, 1.5 and 3.5 seconds after it was asked.
        self._track_lock = threading.Lock()
        # An exchange at the live edge waits seconds for the next segment to
        # be made, and it used to hold the exchange lock all that time --
        # so a switch's ask for the new channel's audio, and the exchanges
        # keeping the other channels up, queued behind it: on a box (.95,
        # 2026-12-07) four switches in five each waited for the next video
        # segment, and MS NOW's audio went twenty seconds without a turn.
        # The lock is now let go for the request itself and taken back to
        # read the answer. A plain ask (no seek, no other channel) still
        # waits for one already out rather than sending a second -- it would
        # bring the same four megabytes of video -- so ``_pumping`` marks
        # one in flight and ``_idle`` says when it is back.
        self._pumping = False
        self._idle = threading.Condition(self._lock)

    # -- audio tracks ----------------------------------------------------
    #
    # A multiview mosaic carries one audio track per channel, every one under
    # the same itag (149, and 148), told apart only by xtags -- eight of them
    # for four channels, a Primary and a Secondary each. Everything in the
    # bridge is keyed by itag, so each track gets a virtual itag of its own:
    # (track + 1) * 1000 + itag. The real (itag, lastModified, xtags) is only
    # ever used to talk to the server; the manifest, the cache, the
    # initialisation and the re-signalling all see the virtual one.
    #
    # The server sends the one audio track it is offered, so audio that
    # arrives belongs to the track the request offered -- which is recorded
    # per exchange, under the lock, rather than read off the response.

    TRACK_BASE = 1000

    def set_tracks(self, track_entries, current=0, labels=None):
        """Audio tracks as lists of (itag, lastModified, xtags), one list
        per track, best rendition first."""
        self.track_entries = [list(entries) for entries in track_entries]
        self.track_labels = dict(labels or {})
        self._audio_itags = {entry[0] for entries in self.track_entries
                             for entry in entries}
        for number, entries in enumerate(self.track_entries):
            for entry in entries:
                self.entries[self.virtual(number, entry[0])] = entry
        self.track = current
        self.audio = list(self.track_entries[current])

    def virtual(self, track, itag):
        return (track + 1) * self.TRACK_BASE + itag

    def track_of(self, itag):
        """The track a virtual itag belongs to, or None for a real one."""
        if not self.track_entries or itag < self.TRACK_BASE:
            return None
        number = itag // self.TRACK_BASE - 1
        return number if 0 <= number < len(self.track_entries) else None

    def select_track(self, number):
        """Offer this track's audio from the next exchange on."""
        with self._track_lock:
            if number == self.track or not (
                    0 <= number < len(self.track_entries)):
                return
            kodiutils.log("sabr session: audio switched to track %d (%s)"
                          % (number, self.track_labels.get(number, "")))
            self.track = number
            self.audio = list(self.track_entries[number])

    def _active(self, itag, track=None):
        """False for another track's audio: it is not what is being played,
        so it is neither claimed as buffered nor counted for position.

        An exchange passes the track it offered, which a switch on another
        thread may have moved on from by the time the answer is read."""
        number = self.track_of(itag)
        return number is None or number == (
            self.track if track is None else track)

    # -- the conversation ------------------------------------------------

    def _buffered(self):
        """What we hold, with the duration measured rather than assumed.

        One range per unbroken run of sequences. It used to be one range,
        first to last, per track -- fine while a track only ever grew at its
        end, wrong once a switched-to track held 2166 from priming and then
        2171..2173: "2166..2173" told the server 2170 was here, so it never
        sent it, and ISA, waiting on exactly 2170, stalled for good.

        A BufferedRange says how much time it covers, and the length was a
        flat five seconds per segment -- a constant taken from live video.
        Audio segments are not that length, so the claim overstated what we
        held, the server counted the next one as already delivered, and it
        never arrived: "gave up waiting for 3 of 150", over and over, while
        video ran fine.

        The start times of the segments actually held give the real spacing,
        so the claim is built from those and only falls back to the constant
        for a track holding a single segment.
        """
        claims = []
        for itag, seen in sorted(self.held.items()):
            entry = self.entries.get(itag)
            if not entry or not self._active(itag, self._exchange_track):
                continue
            if itag in self._audio_itags and self.track_entries:
                continue    # a real audio itag never holds anything here
            if self._floor is not None:
                # What was let go is no longer held: claiming it would stop
                # the server sending it again for a rewind.
                kept = self.segments.get(itag) or {}
                seen = dict((s, t) for s, t in list(seen.items())
                            if s in kept)
                if not seen:
                    continue
            for first, last in _runs(seen):
                claims.append(sabr.buffered_range(
                    entry, seen[first], seen[last] - seen[first]
                    + _spacing(seen), first, last))
        return claims

    def fetch(self, ready=None, seek=None):
        """One exchange, one at a time. Returns the sequences that completed.

        ``ready`` is asked again once the lock is held. A request that queued
        behind another thread's exchange often finds its segment arrived on
        that exchange, and starting one more -- at the live edge, a wait of
        seconds for the next segment -- only delays an answer already here.
        """
        with self._lock:
            while True:
                if ready is not None and ready():
                    return []
                if seek is not None or not self._pumping:
                    break
                # The plain ask already out may bring this one too.
                if not self._idle.wait(30):
                    break
            plain = seek is None
            if plain:
                self._pumping = True
            try:
                self._seek = seek
                done = self._fetch()
            finally:
                if plain:
                    self._pumping = False
                self._idle.notify_all()
            refresh = bool(done) and self._start_refresh()
        if refresh:
            if self.background:
                threading.Thread(target=self._refresh_others,
                                 name="sabr-tracks", daemon=True).start()
            else:
                self._refresh_others()
        return done

    def _fetch(self):
        return self._exchange()

    def _exchange(self, track=None):
        """One request and its answer. Called with the exchange lock held;
        it is let go while the request is out (see ``_pumping``). ``track``
        offers another channel's audio and leaves the session's position
        where the playing channel has it."""
        with self._track_lock:
            # Track and audio together: a switch between reading one and
            # the other would offer one track's audio and file what came
            # back under another.
            if track is None:
                self._exchange_track, audio = self.track, list(self.audio)
            else:
                self._exchange_track = track
                audio = list(self.track_entries[track])
        position = self.position if self._seek is None else self._seek
        self._seek = None
        body = sabr.build_request(
            self.config, audio=audio, video=self.video,
            player_time_ms=position,
            max_height=self.wanted_height,
            target_height=self.target_height,
            buffered=self._buffered(),
            context=sabr.streamer_context(info=self.info,
                                          po_token=self.po_token,
                                          echo=self.echo),
            elapsed_ms=int((time.time() - self.started) * 1000))
        offered = self._exchange_track
        self._lock.release()
        try:
            data = self.post(self.url, body)
        finally:
            self._lock.acquire()
        if not data:
            return []
        # Another exchange may have been read meanwhile: this answer is the
        # track this request offered.
        self._exchange_track = offered
        return self._absorb(data, move=track is None)

    def _absorb(self, data, move=True):
        done = []
        # Parts never span answers, and answers are now read one whole one
        # at a time: nothing half-open belongs to this one.
        self._open = {}
        for part_type, payload in sabr.parse_ump(data):
            if part_type == 44:
                raise SabrError(bytes(payload[:60]).decode("ascii", "replace"))
            if part_type == 20:
                self._open_header(payload)
            elif part_type == 21:
                self._append(payload)
            elif part_type == 22:
                finished = self._close(payload)
                if finished:
                    done.append(finished)
            elif part_type == 35:
                for number, _wire, value in sabr.fields(payload):
                    if number == 7 and isinstance(value, bytes):
                        self.echo = value
        # Where the player has got to. It was set once, from the first
        # response, and never moved -- so every later request asked the
        # same question and the server, having already answered it, sent
        # nothing more. ISA then took 404 after 404 for segment 3 and gave
        # up nine seconds in. The captured requests move it: field 28 reads
        # 16239642500, then 16286357588, across one session.
        newest = [max(seen.values()) for itag, seen in self.held.items()
                  if seen and self._active(itag, self._exchange_track)]
        if newest and move:
            self.position = min(newest)
        return done

    def _open_header(self, payload):
        """Open a track's part, which may be a segment or its initialisation.

        A header with no sequence number is not a broken header: it is the
        initialisation segment, sent on its own. Requiring a sequence
        dropped it silently, so /sabr/init had nothing to answer with and
        ISA reported "Download failed, no data" three times before giving
        up. Where the server prepends the initialisation to the first media
        instead -- which it also does -- split_initialisation still finds
        it, so both shapes are handled.
        """
        got = dict((n, v) for n, _w, v in sabr.fields(payload))
        header_id, itag = got.get(1), got.get(3)
        sequence, start = got.get(9), got.get(11)
        if itag is None:
            return
        if self.track_entries and itag in self._audio_itags:
            # Whichever track this exchange offered: it is the only audio
            # the server was given to send.
            itag = self.virtual(self._exchange_track, itag)
        if sequence is None:
            # Field 8 is 1 on these and field 9 absent, on both tracks of an
            # on-demand title:
            #   {1: 0, 2: 11, 3: 150, 4: ..., 6: 0, 8: 1, 10: 32512, ...}
            # Logged once per itag rather than per response, since asking
            # repeatedly used to print it thirty times in one playback.
            if itag not in self._announced:
                self._announced.add(itag)
                kodiutils.log("sabr session: initialisation header for itag "
                              "%s: %s"
                              % (itag, {n: (len(v) if isinstance(v, bytes)
                                            else v)
                                        for n, _w, v in sabr.fields(payload)}))
        # Whatever the server chose from the sets we offered -- the
        # manifest is built from what arrives, not from what we hoped for.
        self._open[header_id] = [itag, sequence, bytearray()]
        if start is not None and sequence is not None:
            self.held.setdefault(itag, {})[sequence] = start

    def _append(self, payload):
        header_id, pos = sabr._ump_varint(payload, 0)
        if header_id is None or header_id not in self._open:
            return
        self._open[header_id][2] += payload[pos:]

    def _close(self, payload):
        header_id, _pos = sabr._ump_varint(payload, 0)
        entry = self._open.pop(header_id, None)
        if not entry:
            return None
        itag, sequence, buffer_ = entry
        data = bytes(buffer_)
        head, media = split_initialisation(data)
        if head:
            # A browser SABR capture of an audio track (itag 149) shows every
            # media payload opening with its own ftyp and moov, not just the
            # first. Keeping only the first one -- which setdefault does --
            # is right if they never change and silently wrong if the track
            # rotates its key, since the moov is where tenc lives and tenc is
            # where the KID and the IV size come from. So say when a payload
            # brings its own, and whether it agrees with the one being
            # served.
            known = self.initialisation.get(itag)
            if known is None:
                self.initialisation[itag] = head
                kodiutils.log("sabr session: itag %s took its initialisation "
                              "from the payload for sequence %s (%d bytes): %s"
                              % (itag, sequence, len(head),
                                 mp4.track_encryption(head)))
            elif head != known and self._reinit.get(itag, 0) < 3:
                self._reinit[itag] = self._reinit.get(itag, 0) + 1
                kodiutils.log("sabr session: itag %s sequence %s carries a "
                              "DIFFERENT initialisation (%d bytes vs %d): "
                              "%s vs %s"
                              % (itag, sequence, len(head), len(known),
                                 mp4.track_encryption(head),
                                 mp4.track_encryption(known)))
            elif self._reinit.get(itag, 0) < 3:
                self._reinit[itag] = self._reinit.get(itag, 0) + 1
                kodiutils.log("sabr session: itag %s sequence %s repeats the "
                              "same initialisation (%d bytes)"
                              % (itag, sequence, len(head)))
        if sequence is None:
            # An initialisation sent on its own: no moof to split at, so the
            # whole part is the initialisation.
            if not head and data:
                self.initialisation.setdefault(itag, data)
            return None
        body = media or data
        self.segments.setdefault(itag, {})[sequence] = body
        # The boxes of the first two fragments of each track, once. On the
        # DASH path fragment 0 of an audio track is a clear lead with no
        # saiz/saio and fragment 1 carries them; a fragment the bridge has
        # assembled wrongly would differ here, and "Decrypt Sample returns
        # failure" is otherwise indistinguishable from a key problem.
        # Four, not two: the first fragment of a track is a clear lead with
        # no saiz or saio, and two dumps only ever showed that one twice --
        # so nothing here has yet seen an encrypted fragment, which is the
        # only kind that can fail to decrypt.
        seen = self._boxed.setdefault(itag, 0)
        if seen < 4:
            self._boxed[itag] = seen + 1
            try:
                boxes = mp4.box_tree(body)
                names = {b.strip() for b in boxes}
                span, count = box_span(body)
                kodiutils.log("sabr session: itag %s fragment %s (%d bytes) "
                              "%s, boxes account for %d of %d bytes across "
                              "%d box(es)%s: %s"
                              % (itag, sequence, len(body),
                                 "ENCRYPTED (saiz/saio present)"
                                 if {"saiz", "saio"} & names else
                                 "clear (no saiz/saio)",
                                 span, len(body), count,
                                 "" if span == len(body) else
                                 "  << MISMATCH: %+d" % (span - len(body)),
                                 " ".join(boxes)))
                # An encrypted fragment is the only kind that can fail to
                # decrypt, and every parameter the CDM is given about it
                # comes from saiz/saio. Measure where that region is
                # instead of assuming the bridge served it whole.
                if {"saiz", "saio"} & names:
                    kodiutils.log("sabr session: itag %s fragment %s aux: %s"
                                  % (itag, sequence,
                                     mp4.aux_report(
                                         body,
                                         self.initialisation.get(itag, b""))))
            except Exception as exc:
                kodiutils.log("sabr session: could not walk itag %s: %s"
                              % (itag, exc))
        return (itag, sequence)

    # -- what the bridge asks for ----------------------------------------

    def initialisation_for(self, itag):
        """The init segment, fetching until one has been seen.

        Trimmed to ftyp and moov: what SABR calls the initialisation also
        carries the sidx, which the file counts as its index and the DASH
        path never puts in front of the media.
        """
        number = self.track_of(itag)
        for _ in range(PUMP_LIMIT):
            if itag in self.initialisation:
                return mp4.movie_header(self.initialisation[itag])
            if number is not None:
                self.select_track(number)
            if not self.fetch():
                time.sleep(1)
        return mp4.movie_header(self.initialisation.get(itag, b""))

    def segment(self, itag, sequence):
        """Segment `sequence` of `itag`, pumping the session until it lands.

        Another thread may be pumping for its own track and land this one on
        the way, so the cache is checked before every exchange rather than
        only before the first.
        """
        if itag not in self.respell:
            return self._segment(itag, sequence)
        data, why = mp4.explicit_subsamples(self._segment(itag, sequence))
        if why and self.respell_said.get(itag) != why:
            # Once per reason per track: on live the answer can change part
            # way through, and a fragment served unrewritten is exactly the
            # one that will be noise on ISA 21.
            self.respell_said[itag] = why
            kodiutils.log("sabr session: itag %s not re-signalled -- %s"
                          % (itag, why))
        return data

    def _segment(self, itag, sequence):
        number = self.track_of(itag)
        for attempt in range(PUMP_LIMIT):
            held = self.segments.get(itag) or {}
            if sequence in held:
                if number is not None and not attempt and self.keep_tracks:
                    # Another channel's audio already here -- kept up by
                    # _refresh_others -- is still the switch: the exchanges
                    # from now on offer this track.
                    self.select_track(number)
                return self._served(number, held[sequence], sequence, itag)
            if number is not None:
                if attempt and self.track != number:
                    # Another request switched tracks while this one was
                    # pumping: ISA has moved on, and carrying on would
                    # switch the session back to the track it left. The
                    # bridge now answers ISA "not yet" and keeps pumping in
                    # the background (license_proxy), so an abandoned
                    # request outlives the switch that abandoned it.
                    kodiutils.log("sabr session: dropping %d of %d -- the "
                                  "audio moved to track %d"
                                  % (sequence, itag, self.track))
                    return b""
                # ISA asks for the track Kodi's audio menu is on. A request
                # for another track's audio is the switch.
                self.select_track(number)
                if any(s > sequence for s in held) or self._below_floor(sequence):
                    # The server has moved this track past the segment, or
                    # never sends a mosaic's audio that far behind its
                    # video, and will not go back for it (see _stand_in).
                    stand_in = self._stand_in(itag, sequence)
                    if stand_in is not None:
                        return stand_in
            # Let go to save memory and asked for again -- a rewind of more
            # than KEEP_BEHIND: asked for from its own time, as a switch is.
            again = (number is None and self._floor is not None
                     and sequence < self._floor
                     and sequence in (self.held.get(itag) or {}))
            if again and not attempt:
                kodiutils.log("sabr session: %d of %d was let go; asking for "
                              "it again from %s ms"
                              % (sequence, itag, self._start_of(sequence)))
            if held and sequence < min(held) and number is None and not again:
                # Older than anything the session has seen. The window moved
                # on and this cannot be served; saying so beats an empty body
                # that ISA would read as a broken segment.
                raise SabrError("segment %d of %d is behind the session"
                                % (sequence, itag))
            # Another track's audio starts where ISA asks for it, not where
            # the session has got to: the first ask after a switch carries a
            # player time inside the segment before the one wanted, because
            # the server sends from the segment after the one a player time
            # falls in. That brings it when the server has not yet sent
            # video more than two segments past it -- at the start of a
            # play; otherwise the stand-in above covers the one segment.
            seek = (self._start_of(sequence)
                    if number is not None or again else None)
            if seek is not None and not attempt and number is not None:
                kodiutils.log("sabr session: track %d needs %d; asking from "
                              "%d ms" % (number, sequence, seek))
            got = self.fetch(
                ready=lambda: sequence in (self.segments.get(itag) or {}),
                seek=seek)
            if seek is not None:
                came = sorted(s for i, s in got or () if i == itag)
                if came and sequence not in came:
                    kodiutils.log("sabr session: asked for %d of %d, got %s"
                                  % (sequence, itag, came))
            held = self.segments.get(itag) or {}
            if sequence in held:
                return self._served(number, held[sequence], sequence, itag)
            if not got and attempt:
                # Nothing came back: the live edge has not produced it yet.
                time.sleep(1)
        if number is not None:
            stand_in = self._stand_in(itag, sequence)
            if stand_in is not None:
                return stand_in
        # What the session actually holds, so a stall says whether the
        # segment never arrived or was never asked for correctly.
        kodiutils.log("sabr session: gave up waiting for %d of %d; holds %s"
                      % (sequence, itag,
                         _describe(self.segments.get(itag) or {})))
        return b""

    def _served(self, number, data, sequence=None, itag=None):
        if sequence is not None:
            self._let_go(sequence)
        if number is not None:
            self._last_served_track = number
            if sequence is not None:
                self._remember(itag, sequence, data,
                               self.track_labels.get(number, "track %d" % number))
        return data

    # Every segment used to be kept for the whole playback: about 4.5 MB per
    # five seconds of 1080p, over 3 GB an hour of live TV, until Kodi ran out
    # of memory. ISA reads a few segments ahead of what is shown, so only a
    # rewind ever asks for one far behind; the last five minutes are kept
    # for that, and anything older is fetched again if it is ever asked for.
    KEEP_BEHIND = 60
    LET_GO_EVERY = 6

    def _let_go(self, sequence):
        """Drop every track's segments more than KEEP_BEHIND behind the one
        just served. Their start times stay in ``held``, which is what a
        later ask for one needs (_start_of)."""
        floor = sequence - self.KEEP_BEHIND
        if self._floor is not None and floor < self._floor + self.LET_GO_EVERY:
            return
        # Not while an answer is being filed; the next segment served will
        # try again.
        if not self._lock.acquire(False):
            return
        try:
            dropped = 0
            for kept in list(self.segments.values()):
                for old in [s for s in list(kept) if s < floor]:
                    kept.pop(old, None)
                    dropped += 1
            if self._floor is None and dropped:
                kodiutils.log("sabr session: keeping the last %d segments; "
                              "letting go of those before %d"
                              % (self.KEEP_BEHIND, floor))
            if dropped or self._floor is not None:
                self._floor = floor
        finally:
            self._lock.release()

    def _remember(self, itag, sequence, data, label):
        """Note what ISA was given for an audio sequence."""
        if itag is None or self.track_of(itag) is None:
            return
        real = itag % self.TRACK_BASE
        self._heard[(real, sequence)] = (label, data)
        # list() first: requests answered from the cache do this outside the
        # exchange lock, on more than one thread.
        for key in [k for k in list(self._heard) if k[1] < sequence - 40]:
            self._heard.pop(key, None)

    def _below_floor(self, sequence):
        """Whether a mosaic's server will refuse this audio sequence.

        Every multiview switch logged on a box fits it: the server sends a
        switched-to track's audio no further back than two segments behind
        the newest video it has sent (2170/2173, 2258/2261, 2415/2418,
        2463/2466, 6049/6053...). Asking anyway cost an exchange, and the
        cookieless ask .88 added cost one more and brought nothing nine
        times in nine. Single channels are not like this -- a Secondary
        track on E! came from 1220724, four behind its video -- so they are
        always asked."""
        if not self.composite:
            return False
        video = [max(seen) for itag, seen in self.held.items()
                 if seen and self.track_of(itag) is None
                 and itag not in self._audio_itags]
        return bool(video) and sequence < max(video) - 2

    def _stand_in(self, itag, sequence):
        """The same segment of another track, for the one segment a switch
        cannot get from the server; None when no track holds it.

        Every switch logged on a box fits one rule: the server sends a
        track's audio no further back than two segments behind the newest
        video it has sent, whatever the player time and whatever the
        request claims -- wanted 2170, 2258, 2415, 2463 with video sent to
        2173, 2261, 2418, 2466; first audio sent 2171, 2259, 2416, 2464;
        and asked again from earlier, nothing at all, for twenty seconds,
        until ISA gave up and the picture froze. ISA keeps video about
        three segments ahead of what it plays, so the segment it resumes a
        new track on is the one the server will not send.

        Every track of a title shares the key, the initialisation and the
        timeline -- the same sequence starts at the same time in each -- so
        the track that was playing, which holds that segment, can stand in
        for it. The switch is heard one segment later; the picture never
        stops.

        What ISA was last given for that sequence comes first, whichever
        track it came from: that is what was being heard. Taking any track
        that held it made one switch on a box play FOX, then MS NOW, then
        BBC for the segments it covered."""
        real = itag % self.TRACK_BASE
        heard = self._heard.get((real, sequence))
        if heard is not None:
            label, data = heard
            kodiutils.log("sabr session: the server will not go back for %d "
                          "of %d; serving what was playing (%s) for that "
                          "segment" % (sequence, itag, label))
            self._remember(itag, sequence, data, label)
            return data
        candidates = [self.virtual(n, real)
                      for n in range(len(self.track_entries))]
        last = getattr(self, "_last_served_track", None)
        if last is not None:
            preferred = self.virtual(last, real)
            candidates.sort(key=lambda candidate: candidate != preferred)
        for candidate in candidates:
            if candidate == itag:
                continue
            data = (self.segments.get(candidate) or {}).get(sequence)
            if data is not None:
                label = self.track_labels.get(self.track_of(candidate),
                                              "another track")
                kodiutils.log("sabr session: the server will not go back for "
                              "%d of %d; serving %s's (%d) for that segment"
                              % (sequence, itag, label, candidate))
                self._remember(itag, sequence, data, label)
                return data
        return None

    def prime(self, minimum=2):
        """Fetch until every track holds `minimum` segments, or give up.

        A manifest needs a number to start from, and a freshly opened
        session has none: the service opens it on the first request, which
        is the manifest request.

        Two segments, not one, because the manifest also has to state how
        long a fragment is, and one segment gives nothing to measure -- the
        duration then fell back to a five second constant while the
        fragments were four times that, which is a timeline ISA cannot map
        onto the media it receives.
        """
        for attempt in range(PUMP_LIMIT):
            if self.segments and all(len(held) >= minimum
                                     for held in self.segments.values()):
                return True
            if not self.fetch() and attempt:
                time.sleep(1)
        counts = {itag: len(held) for itag, held in self.segments.items()}
        kodiutils.log("sabr session: primed %d times, holding %s"
                      % (PUMP_LIMIT, counts or "nothing"))
        return bool(self.segments)

    # -- the other channels' audio -----------------------------------------
    #
    # A mosaic's server sends a newly offered track's audio no further back
    # than two segments behind the newest video it has sent, and ISA plays
    # about three behind that -- so the segment a switch resumes on could
    # never come from the server, and the old channel's stood in for it:
    # up to five seconds of FOX after picking CNN (2026-12-07, .94: "it
    # still plays old audio for a few seconds"). Asked for while they are
    # new, every channel's segments do come. So after each exchange that
    # brought something, each channel not being played is asked for what it
    # lacks up to the newest video -- one short exchange per channel per
    # segment, about 87 KB of audio each -- and a switch finds the segment
    # it resumes on already here, in the channel picked.

    REFRESH_PER_TRACK = 4

    def _newest(self, number=None):
        """Newest sequence held for audio track ``number``, or for video
        when None; None when there is none."""
        try:
            found = [max(seen) for itag, seen in list(self.segments.items())
                     if seen and (self.track_of(itag) == number if number
                                  is not None else (self.track_of(itag) is None
                                                    and itag not in
                                                    self._audio_itags))]
        except RuntimeError:    # another thread added a track meanwhile
            return None
        return max(found) if found else None

    def _behind(self):
        """The channels not being played whose audio stops short of the
        video, for a mosaic or a live channel once it is playing.

        A live channel's Secondary audio is kept up the same way. On a box
        (.97, WTAE), the first ask after offering Secondary was held by the
        server 3.8 s -- when priming it, and again when switching to it five
        minutes later, which was 5 s of silence -- while every ask after
        that came in a tenth of a second. Kept up as it is made, the switch
        finds its segments here. Not for on-demand titles: nothing there is
        held at an edge, and a dub kept up would double what is fetched."""
        if not (self.keep_tracks and (self.composite or self.live)
                and len(self.track_entries) > 1):
            return []
        video = self._newest()
        if video is None:
            return []
        behind = []
        for number in range(len(self.track_entries)):
            newest = self._newest(number)
            if number != self.track and (newest is None or newest < video):
                behind.append(number)
        return behind

    def _start_refresh(self):
        with self._track_lock:
            if self._refreshing or not self._behind():
                return False
            self._refreshing = True
            return True

    def _refresh_others(self):
        """Bring every other channel's audio up to the newest video, one
        exchange at a time so ISA's own asks get in between."""
        try:
            for number in self._behind():
                for _ in range(self.REFRESH_PER_TRACK):
                    with self._lock:
                        if number == self.track:
                            break
                        video = self._newest()
                        before = self._newest(number)
                        if video is None or (before is not None
                                             and before >= video):
                            break
                        want = video - 3 if before is None else max(
                            before + 1, video - 3)
                        # The playing channel's position is the session's;
                        # asking for another channel from further back does
                        # not move it (_exchange with a track).
                        self._seek = self._start_of(want)
                        started = time.time()
                        came = self._exchange(track=number)
                        took = time.time() - started
                        # Video in a refresh's answer is fetched twice: the
                        # Secondary prime on WTAE brought 4.5 MB of video it
                        # already held. Said, so a box log shows the cost.
                        video = sorted(seq for itag, seq in came
                                       if self.track_of(itag) is None
                                       and itag not in self._audio_itags)
                        if took > 1.5 or video or not self._refresh_said:
                            self._refresh_said = True
                            kodiutils.log(
                                "sabr session: keeping %s's audio up with the "
                                "video: asked from %d, now holds to %s (%.1fs)"
                                "%s" % (self.track_labels.get(number, number),
                                        want, self._newest(number), took,
                                        "; video came too: %s" % video
                                        if video else ""))
                        if self._newest(number) == before:
                            break    # nothing newer made yet
        except Exception as exc:  # noqa: BLE001 -- a refresh is optional
            kodiutils.log("sabr session: could not keep the other channels' "
                          "audio: %s" % exc)
        finally:
            with self._track_lock:
                self._refreshing = False

    def _start_of(self, sequence):
        """A player time that makes the server send segment ``sequence``.

        Not the segment's own start: the server reads a player time as
        "playing the segment this falls in" and sends from the one after.
        On a box, asked from the start of 2170 it sent 2171, 2172, 2173 and
        never 2170, and ISA waited on 2170 until it gave up. So: the middle
        of the segment before, from whichever track holds both (live tracks
        share their numbering); half a segment early when only this one is
        known. None when no track has seen it."""
        middles, starts = [], []
        for seen in self.held.values():
            if sequence in seen:
                starts.append(seen[sequence])
                if sequence - 1 in seen and seen[sequence - 1] < seen[sequence]:
                    middles.append((seen[sequence - 1] + seen[sequence]) // 2)
        if middles:
            return min(middles)
        if starts:
            return max(0, min(starts) - 2500)
        return None

    def prime_tracks(self):
        """Fetch until every audio track has arrived once, then go back to
        the one that was playing. The manifest needs each track's key id
        and first sequence, and both come out of its own first segment."""
        if len(self.track_entries) < 2:
            return
        playing = self.track
        for number in range(len(self.track_entries)):
            if number == playing:
                continue
            self.select_track(number)
            for attempt in range(PUMP_LIMIT):
                if any(self.track_of(i) == number for i in self.segments):
                    break
                if not self.fetch() and attempt:
                    time.sleep(1)
        self.select_track(playing)
        self.keep_tracks = True

    def first_sequence(self, itag):
        held = self.segments.get(itag) or {}
        return min(held) if held else 0
