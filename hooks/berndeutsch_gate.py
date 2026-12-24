#!/usr/bin/env python3
"""UserPromptSubmit hook: inject the Bärndütsch rulebook when the prompt is in
Bernese German.

The rulebook otherwise lives in a memory or preferences file that is only
sometimes in context, and when it is absent the model falls back on a generic
Swiss German prior that drifts toward Zurich forms. This makes the injection
deterministic.

Detection is never a hard gate. The injected text is conditional ("if this
message is Bärndütsch, ..."), so a false positive cannot change the language of
an English answer. Put [hd] anywhere in a prompt to suppress it for that turn.

Contract: this runs on every prompt the user submits, so it must never break
one. Any internal error exits 0 with no output.
"""

import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

# Scoring looks at a bounded window, never the whole prompt: a pasted file can
# be megabytes, and an unbounded scan is how a prompt-submission hook ends up
# stalling on its own timeout. The window is head AND tail, because the usual
# shape of a large prompt is a paste with the actual question either before or
# after it, and a head-only window misses the second case entirely.
SCAN_HEAD = 3000
SCAN_TAIL = 3000
# How much raw text to keep before normalising and substituting. Eight times
# the window, because every transform can only shrink the text and the head
# still has to be SCAN_HEAD long when they are done.
PRECUT = 8

# Two tiers, and both of them decide something.
#
# DECISIVE: a word that cannot plausibly appear in English or German running
# text. One is enough. This is where the second-person -sch verb forms live,
# because they carry most of the signal in real conversational Bernese. A
# blanket "-sch" rule is not usable, since German is full of -isch adjectives
# (technisch, logisch, praktisch), so the productive forms are listed.
#
# The -sch forms are not enough on their own, though: an imperative, a
# first-person statement or a bare greeting contains none of them. Nor is the
# singular enough: the polite form in Bernese is the second person PLURAL
# (heit, chömet, dihr), which is exactly what a stranger writes first. So the list
# also carries everyday nouns and adverbs, and the l-vocalised spellings this
# repository's own rulebook prescribes (aues, viu, schnäu, chüngu), which
# were conspicuously missing while the non-vocalised vilmal was present.
DECISIVE = frozenset("""
bärndütsch berndütsch baernduetsch bärndütschi
isch isches sisch
gsy gsii gseh gsehsch
hesch heschs chasch machsch weisch bisch wottsch chunnsch gisch nimmsch
seisch tuesch muesch gohsch blybsch luegsch sägsch findsch bruuchsch
verstahsch chöisch dörfsch söttisch wirsch wohnsch schaffsch schrybsch
redsch chouffsch heissisch wosch chunsch meinsch gasch gahsch
chömet chöit gö dihr
öppis öpper öppe mängisch itz sött söu söue wöu gäud niemer
stöh schtöh stöi schtöi
chli chunt chunnt chume chumme chöme chömme chöi göh göi
müesse müesset chönne
nüme nümme müed gärn üs üsi üse
zyt schrybe schrybt blybe blybt zäme wyt myni gsäh wotsch
gseht gschribe ggange chönnt chönnte tuet gnoh gläse
verschobe gschaffet gschickt gwartet gluegt gsprunge dänkt gwüsst
machemer gömer simer gmacht gseit gwüss mitenand sälber eifach gäbig
öbe äbe grüessech vilmal gäng äuä äuwä nüt nüüt geits gaht gahts goht gohts
meiteli gieu hegu
aues viu viumau viumou schnäu chüngu wüescht gnue luschtig
gipfeli bierli hüsli momäntli chindli böxli vögeli meitli brötli
stückli züpfli chüechli gläsli schöggeli chatzli hündli fänschterli
ahnig louf louft chlepfe chlepft poschte poschtet guete
lueg luegit schryb schrybit säg sägit öb mues muess churz
mäntig zischtig mittwuch donnschtig fritig samschtig sunntig
ändrig sitzig rächnig wohnig ladig bschtellig zahlig meinig ornig rüschtig
zwe zwee zwöi drü füf sächs sibe nün euf zwöuf zwänzg drissg vierzg füfzg tuusig
übermorn geschter vorgeschter aabe morge namittag nomittag
liebschte beschte schönschte gröschte schnäuschte deheime
wäri wärsch wärit wetti wettsch wettit giengsch giengit
chiem chiemsch chiemti hätti hättsch hättit täti tätsch jä
chönnti chönntsch müessti müesstisch chunnti
""".split())

# SUPPORTING: genuinely Bernese, but each one collides with a real word or a
# technical token somewhere, so on its own it decides nothing and two are
# needed, and they must be two DIFFERENT words: "Configure the Lustre NID and
# the nid mapping" is one word twice, not two markers.
#
# gsi is the DynamoDB Global Secondary Index, gha is GitHub Actions, nit is the
# English noun in "nit-picking", chum is an English word, kei is Dutch, nid is
# French for nest and an HPC network identifier. Each of those fired on ordinary
# prompts while it was treated as decisive; gha did it on every CI question.
#
# Also demoted rather than dropped: hämmer is the German plural of Hammer,
# geng is a common Chinese surname, gits is an English plural, and gäu is a
# German toponym (das Gäu, Bezirk Gäu SO, Gäuboden). Each is real Bernese, and
# none of them should decide a prompt on its own.
#
# Removed outright from both tiers: ig, aui, ke, wei. IG, AUI and KE are
# ordinary acronyms and Wei is a common Chinese given name, so two of them in
# one English engineering prompt cleared the supporting bar between them. aui
# is the l-vocalised "alli" and belongs in the language, but AUI is an acronym
# and aues covers the same ground without the collision.
#
# aut, modi and ching are supporting rather than decisive for the same reason:
# AUT is "application under test", modi is Italian and a surname, Ching is a
# Chinese surname.
#
# gange was DECISIVE and is now merely supporting: "im Gange" and "am Gange"
# are ordinary German, tokens are lowercased before matching, and a single
# German sentence about a migration in progress therefore fired the full
# rulebook AND consumed the session's one full injection. The doubled ggange,
# which is what this repository's own rulebook actually prescribes for the
# participle, has no German reading and takes its place in the decisive tier.
#
# het is the copula and is everywhere in real Bernese, so it is supporting
# rather than decisive. mys and gly likewise: MYS is the ISO 3166-1 code for
# Malaysia and Gly is the three-letter code for glycine, and both are
# low-frequency next to myni, zyt and schrybe.
#
# sy, si and ig were here and are now in neither tier. si and sy are adjacent
# COLUMN HEADINGS in vmstat and top output, so pasting a performance dump into
# an English debugging question cleared the bar on its own.
#
# Deliberately absent from both tiers: halt, grad, wäge, sowieso, säge,
# mer, hoi, and bare git. (merci WAS in this list and is now supporting and
# weak in round 21 and dropped outright in round 22, for being French.)
# They are ordinary German or English words or, in the case of mer, fall out of
# a URL path once tokens are split on non-letters. Any two of them reached the
# bar on prompts with no dialect at all, and git reached it twice in one shell
# command.
SUPPORTING = frozenset("""
nid nit gsi gha kei chum witt geng gits hämmer gäu aut modi ching gange
het mys gly heit
hei cha wott gah luege scho öi nöime hüt dänk söll nei guet geit verstande morn zäh zwo
wär hätt tät wett andersch gieng
znüni zmorge zobe zvieri meitschi bueb
""".split())

# A subset of SUPPORTING, and the reason two markers were not enough.
#
# Requiring two DISTINCT supporting words stops one ambiguous token from
# deciding a prompt, but it does nothing when a single sentence naturally
# carries two of them, and a technical prompt does exactly that. "Update the
# GHA workflow and the DynamoDB GSI projection" is ordinary English and fired
# the gate, as did "the KEI report and the Lustre NID mapping", the German "Es
# gibt zwei Modi, und die Migration ist noch im Gange", and the bare URL path
# "GET /api/het/modi returns 500".
#
# What those have in common is not that they are acronyms. It is that each word
# is ALSO an ordinary word, an acronym or an identifier fragment in the register
# this hook runs in, so they cluster: one such coincidence in a sentence makes a
# second one likely rather than unlikely. An earlier version of this set covered
# only the acronyms and the German and URL cases walked straight through it.
#
# Two of these together therefore decide nothing. Three do, because a sentence
# with three separate collisions in it is no longer a coincidence.
#
# A WEAK marker also has to be written in lower case to count at all, which is
# the evidence the earlier version threw away by lowercasing before matching.
# The collision is nearly always with an ACRONYM or with a GERMAN NOUN, and both
# of those are capitalised while the Bernese word is not: "the Lustre NID
# mapping" and "im Gange" and "zwei Modi" and "Prime Minister Modi" are all
# capitalised, and Bernese `nid`, `gange`, `modi` in running text are not.
#
# nid is deliberately NOT here, and het is. They are the negation and the
# auxiliary, the commonest two-marker shape in the language, and requiring a
# third silenced "Das het nid klappt" and "Er het nid welle". Keeping nid out is
# enough for the pair to reach two: het is weak, nid is not, so the match is
# never all-weak. het itself has to be weak, because Dutch "Het ... de geit ..."
# is otherwise two ordinary markers rather than two collision-prone ones.
WEAK = frozenset("""
nit gsi gha kei aut mys gly het geit hei nei verstande morn zäh zwo
modi ching geng chum gits cha gange witt hämmer gäu heit
wär hätt tät wett gieng guet
""".split())

# One decisive marker fires. Otherwise two DISTINCT supporting markers are
# required, so neither a single ambiguous token nor one token repeated can
# trigger on an English or German prompt. If every one of them is WEAK, three
# are required instead.
MIN_SUPPORTING = 2
MIN_WEAK_ONLY = 3

# The rulebook's own rules, applied to the marker lists instead of being
# hand-copied into them. Two whole categories of everyday Bernese were silently
# undetected because the lists carried one spelling of a word the rules say has
# two, and one shape of a verb the language uses constantly.

# nd -> ng. rules/schrybwys.md prescribes the velarisation (Ching, angers,
# mitenang, Hang), and both tiers carried only the nd spelling, so a writer
# following this repository's own rulebook went undetected: "I ha das nid
# verstange", "Sali mitenang", "Fingsch du das o". Derived rather than listed,
# because a list needs every twin remembered and this cannot forget one.
# The velarisation is a rule about a CLUSTER inside a word, not about the two
# letters wherever they meet. In "bärndütsch" the n and the d are on either side
# of a compound seam (bärn + dütsch), and applying the rule there manufactured
# bärngütsch, berngütsch, baernguetsch and bärngütschi, four words nobody has
# ever written. Harmless, but a rule that generates markers has to be right
# about what it generates, because there is no list to read afterwards.
SEAMS = ("dütsch", "duetsch")


def velarised(markers):
    return frozenset(m.replace("nd", "ng") for m in markers
                     if "nd" in m and not any(seam in m for seam in SEAMS))


# Separable prefixes. The perfect is the only past tense the language has, and
# a participle takes its prefix in front of the ge-: zuegmacht, ufgschribe,
# dürgläse, usegange. Listing gmacht and gschribe therefore missed the perfect
# in exactly the sentences where it does the work, seven of eight in the
# labelled set. Matching a listed participle as a SUFFIX behind a known prefix
# covers the paradigm without enumerating the cross product.
PREFIXES = tuple("""
uf zue ab dür use ine ache uehe abe vor no mit y a i um
""".split())
# Only participles, not every marker: "ufisch" is not a word, and allowing any
# marker to be suffixed would let a prefix manufacture matches.
PARTICIPLES = frozenset("""
gmacht gschribe gläse ggange gseit gnoh gseh gsy gsii boue gschaffet gschickt
gnu gwüsst gfunde gha gsprunge gschlafe gläbt gwartet gluegt choufft
verschobe verstande vergässe
""".split())


# The cross product is 400 tokens, 367 of which pass, and every one that
# does is DECISIVE, so a
# single wrong combination injects the whole rulebook. Checked against a
# 234k-word dictionary, exactly one collided: "agha", which is an English word
# (an Ottoman title) generated by the one-letter prefix a- on gha. The
# one-letter prefixes are real (y- for "ein", a- for "an") but they produce
# four- and five-letter tokens, which is where both the collision and all the
# nonsense live. A minimum length keeps ygschribe and umboue and drops agha,
# igsy, agnu and the rest.
MIN_PREFIXED = 6
# German's INSEPARABLE prefixes, which must never appear in PREFIXES. This is
# the rule that was violated: über + bracht is "überbracht", ordinary German,
# and it went into the decisive tier. A dictionary check would have caught it
# and did not, because the dictionary on this machine is English. The rule is
# checkable offline and names the actual cause instead of sampling for it.
GERMAN_INSEPARABLE = frozenset("""
be emp ent er ge miss ver zer über unter durch hinter wider
""".split())


# German -lich becomes Bernese -lech, and the class is fully productive:
# möglech, natürlech, wüklech, fründlechi, härzlechi. Three sentences in the
# labelled set were carried by nothing else. A suffix rule covers the class;
# a list would need every adjective in the language.
LECH_RE = re.compile(r"^\w{2,}lech(i|e|er|s|te|schte)?$")
# German's collisions with -lech, and they are a closed set. "Blech" is a noun
# with a productive compound class (Schutzblech, Backblech, Wellblech,
# Feinblech), and "schlecht" is an everyday adjective whose inflected forms end
# in -lechte. Both matched and both injected the full rulebook on plain German.
# Every stem that ends in -lech and is not Bernese. The last three came out of
# the dictionary check the moment it was pointed at the suffix rule rather than
# only at the two set-valued rules; adramelech is a demon in the Book of Kings.
#
# beslech and geslech are the DUTCH twins of schlech, and they are what a
# dictionary check on this machine can never find: the word list is English.
# Bare "slechte" is safe by accident, because LECH_RE wants two characters in
# front of the -lech and it has one. Its prefixed forms are not: beslechte
# (settled), geslechte (razed) and onbeslechte (unsettled) are ordinary Dutch,
# they match, and the -lech rule is DECISIVE, so one of them injected the full
# 11 KB rulebook and spent the session's single injection on a Dutch sentence.
#
# The two stems and not the bare "slech" they share. The s in a Bernese -lech
# adjective usually belongs to the word in front of the suffix, so "slech"
# blocks hüslech, grüslech, hässlech and schliesslech, four ordinary words, one
# of them everyday. A guard against another language must not cost this one a
# whole shape of adjective.
LECH_NOT = ("blech", "schlech", "beslech", "geslech", "flecht", "cromlech",
            "stilech", "kreplech", "parfleche", "teiglech", "melech", "archlech")


def suffixed(token):
    """True for the -lech adjective class, which German spells -lich."""
    if LECH_RE.match(token) is None:
        return False
    # One test, at every strip depth, against every German stem. A German stem
    # can sit at the HEAD of a compound (grottenschlecht is a Duden headword),
    # where startswith cannot see it, and the longest inflection LECH_RE allows
    # is "schte", so five characters have to come off, not four.
    return not any(token[:len(token) - n].endswith(x)
                   for n in range(0, 6) for x in LECH_NOT)


def prefixed(token):
    """True when the token is a listed participle behind a separable prefix."""
    if len(token) < MIN_PREFIXED:
        return False
    for prefix in PREFIXES:
        if token.startswith(prefix) and token[len(prefix):] in PARTICIPLES:
            return True
    return False


# The derived twins join the tier their source came from, so a velarised
# decisive marker stays decisive and a velarised supporting one stays
# supporting. Computed at import: the lists above stay readable as the thing a
# human maintains, and the rules stay in one place.
#
# WEAK is deliberately NOT propagated, and this has now been reported twice as
# an inconsistency, so: collision-proneness is a property of the SPELLING, not
# of the word, and velarisation is exactly what destroys the collision.
# `verstande` is weak because German has `verstanden` and `Verstand` one
# character away. Its twin `verstange` has no German or English reading at all
# -- it is in neither /usr/share/dict/words nor web2 -- so requiring three of
# it would cost recall to guard against nothing. Recall is the headline here
# because a miss is silent, and `verstange` is the only word this affects.
# selftest pins it, so a third reviewer gets a failing check rather than a
# comment that disagrees with the code.
# Whose plural is a German word: "die meinige", "das Meinige". The singular
# meinig is only a rare surname and keeps its slot.
IG_NOT = frozenset({"meinig"})


def plural_ig(markers):
    """-ig nouns take -ige in the plural, which is how they usually appear."""
    return frozenset(m + "e" for m in markers
                     if m.endswith("ig") and len(m) > 4 and m not in IG_NOT)


DECISIVE |= plural_ig(DECISIVE)
DECISIVE |= velarised(DECISIVE)
SUPPORTING |= velarised(SUPPORTING)

# Every rule that DERIVES markers instead of listing them, named in one place.
# Two of them expand a set at import and two decide a single token at match
# time, so until now nothing in the file mentioned all four, and the one that
# was forgotten was forgotten in exactly that gap: plural_ig shipped outside
# the mutation-testing scope, which meant the most consequential kind of code
# here -- code that invents markers nobody wrote down -- was measured by
# nothing. selftest.py checks this tuple against the hook's own syntax tree, so
# adding a fifth rule and not listing it here is a failing check rather than a
# silent hole.
GENERATORS = ("plural_ig", "velarised", "prefixed", "suffixed")

# Markers that must be written in lower case to count, or capitalised only at
# the start of a sentence. Every WEAK marker qualifies by construction, and a
# few DECISIVE ones do too: ITZ is a German IT department, and one occurrence
# of a decisive marker injects the whole rulebook, so an acronym reading is
# expensive there rather than merely wrong.
CASED = WEAK | frozenset("itz".split())
# Splitting one list into two invites a typo that leaves an entry unreachable,
# which is the bug scripts/bd-corpus shipped for real. The check lives in
# scripts/selftest.py rather than in an assert here: a hook that raises on a
# prompt is worse for the user than a marker that quietly does nothing, and
# assertions are stripped under python3 -O anyway.
TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
# Characters that split a token but never split a word in prose, so a letter run
# touching one came out of an identifier, a path or an encoded blob rather than
# out of a sentence. The slash and the plus are here because a URL path segment
# ("GET /api/het/modi") and the base64 alphabet produce exactly the same short
# letter runs as a pod-name hash does. Prose uses "and/or", which costs nothing:
# neither half is a marker.
GLUE = frozenset("0123456789_/+")
# A run of non-space that contains a dot between two word characters, or an @,
# or a scheme. Deliberately greedy about what counts as an address: the cost of
# blanking one is losing a word nobody writes in a hostname anyway.
def looks_like_address(chunk):
    """True for a whitespace-delimited chunk that is an address, not a word.

    Plain string tests, deliberately. The first version was a regex of the
    shape \\S*(?:...)\\S*, which backtracks across the whole run at every start
    offset: quadratic, and it hung the hook on a 60 KB paste with no
    whitespace. A prompt hook that hangs is the failure this repository fixed
    in its first review round, and I reintroduced it.
    """
    if "://" in chunk or "@" in chunk:
        return True
    # The FIRST hyphen only. Testing every hyphen re-slices the rest of the
    # chunk each time, which is quadratic: 6000 dashes cost 471 ms. If a later
    # hyphen has a digit after it then so does the first, so one test suffices.
    # The digit is required so the linking hyphen the rulebook teaches
    # ("Wo-n-i", "Änis-Chräbeli") is left alone.
    hyphen = chunk.find("-")
    if hyphen != -1 and any(c.isdigit() for c in chunk[hyphen + 1:]):
        return True
    # A dot between two word characters: a hostname or a filename. find() walks
    # forward rather than scanning every character.
    start = 1
    while True:
        i = chunk.find(".", start, len(chunk) - 1)
        if i < 0:
            return False
        if chunk[i - 1].isalnum() and chunk[i + 1].isalnum():
            return True
        start = i + 1


def looks_like_windows_path(chunk):
    """True for a whitespace-delimited chunk that holds a Windows path.

    Only the two spellings that are hardly ever anything else. A drive: one
    letter, a colon and a backslash, the letter standing alone, so the label in
    "Note:\\r\\nisch" is not one. A share: two backslashes, a name and a further
    backslash, at the start of the chunk or after a quote, a bracket or an
    equals sign; in "one\\\\nline" and in "Merci.\\\\n\\\\nIsch" the pair is an
    escaped line break in the middle of a string.

    And what could well be a string is left alone. "Q:\\nIsch" is a one-letter
    label and an escaped line break far more often than it is a file named
    nIsch on drive Q, so the escapes right behind the colon do not count,
    however many there are: only a backslash after them makes a path, and one
    of any depth brings it. An escaped quote counts as the quote it stands
    for. No Windows name can hold one, and {a:\\"isch\\"} is an object with a
    one-letter key.

    A relative path such as src\\tisch has neither prefix, and nothing tells it
    from "name\\tuet", a tab escape in a pasted string. It is left to the escape
    rule in scan_window, as before: reading a pasted string as a path would
    silence the Bernese in it, and a miss is the worse of the two errors. The
    same goes for what stands behind a space in a path: it is a chunk of its
    own here, and it has lost the prefix.
    """
    chunk = chunk.replace('\\"', '"')
    i = chunk.find(":\\")
    while i != -1:
        if (i and chunk[i - 1].isascii() and chunk[i - 1].isalpha()
                and (i == 1 or not chunk[i - 2].isalnum())):
            # Past the escapes a label can have behind it: a line end, the
            # \r\n of a file from Windows, an empty line, an indent.
            rest = i + 1
            while chunk[rest:rest + 2] in ("\\n", "\\r", "\\t"):
                rest += 2
            if chunk.find("\\", rest) != -1:
                return True
        i = chunk.find(":\\", i + 1)
    i = chunk.find("\\\\")
    if i == -1 or (i and chunk[i - 1] not in "\"'`([{<=„“«»"):
        return False
    # Every backslash of the prefix, because a path pasted out of JSON or a
    # string literal has four of them there.
    name = chunk[i:].lstrip("\\")
    return name[:1].isalnum() and "\\" in name


def strip_windows_paths(text):
    """Take the Windows paths out and leave what stands next to them. Linear.

    The whitespace between two chunks is left exactly as it was: this runs
    before the window is cut, and the cut counts characters.

    The first version blanked the whole chunk, and Bernese that had fired
    before there was a rule for paths went silent with it. The full stop in
    "... uf D:\\daten\\plan. Itz wott i witer." went too, and Itz counts with a
    capital only where a sentence starts. And a log line often has no spaces:
    in {"path":"C:\\\\daten","text":"Chasch mer hälfe?"} the only marker stands
    in the same chunk as the path.
    """
    def line_ends(m):
        chunk = m.group()
        if ":\\\\" not in chunk and "\\\\\\\\" not in chunk:
            return chunk
        # A path with doubled backslashes stands in an escaped string, and a
        # single \n, \r or \t there is a line end or a tab, not a name. Read in
        # pairs, because a folder can end in a pair with a line end behind it.
        return re.sub(r"\\(.)", lambda e: " " if e[1] in "nrt" else e[0], chunk)

    def without_path(m):
        run = m.group()
        if not looks_like_windows_path(run):
            return run
        # What stands in front of it in the same run is an option, a key or a
        # bracket, and goes with it. The path ends with its last name, and a
        # name with the first sign that hardly any name holds. A full stop at
        # the end of the name is the sentence's.
        last = run.rfind("\\") + 1
        name = re.match(r"[\w.$~%#@&+-]*", run[last:]).group().rstrip(".-")
        return run[last + len(name):]

    def around_paths(m):
        chunk = m.group()
        if not looks_like_windows_path(chunk):
            return chunk
        # No Windows name can hold a quote, a < or a |, and hardly any holds
        # one of the other three, so no path reaches across one of these.
        left = re.sub(r"""[^"'<|,;]+""", without_path, chunk)
        # What closed the string or the object around the path ends no
        # sentence, but it would put the next word in the middle of one.
        return left.rstrip(",}|`")

    text = re.sub(r"\S+", line_ends, text)
    return re.sub(r"\S+", around_paths, text)


def strip_addresses(text):
    """Blank every chunk that is an address. Linear in the length of the text."""
    # Per line, not over the whole text. A bare split() collapses \n and \r
    # into spaces, which silently killed both of them in SENTENCE_END: a weak
    # marker capitalised at the start of a NEW LINE stopped counting, so
    # "Hallo\nChum mer wei das luege." went quiet while the same sentence on
    # its own fired.
    return "\n".join(
        " ".join("" if looks_like_address(c) else c for c in line.split())
        for line in text.splitlines())


def _is_word_char(ch):
    """True for exactly the characters TOKEN_RE groups into a token.

    isalpha() is not the same class as `[^\\W\\d_]`: the underscore is excluded
    by both, but isalpha() also rejects a combining mark, and after NFC there
    can still be one (there is no precomposed form for every sequence). Testing
    the real pattern keeps the trim and the tokeniser from disagreeing.
    """
    return TOKEN_RE.fullmatch(ch) is not None


def scan_window(text):
    """The head and tail of the prompt, without scanning the middle of a paste.

    NFC first, because a decomposed umlaut would shatter every marker that
    contains one. Both cuts land on whitespace: slicing mid-word leaves a
    fragment, and a fragment can be a marker that the real text never
    contained, e.g. German "Verzeichnisch..." cut after "...isch".
    """
    # A pre-cut before any transform touches the text. The comment below says
    # addresses are stripped after the window and never before; the three
    # transforms above it were still running on the full prompt.
    #
    # Two-stage, because NFC is essentially the whole cost of this function and
    # it is linear in how much is handed to it. A slice of PRECUT windows cost
    # 70 ms on 500k codepoints that each decompose into three astral ones, over
    # this suite's own 50 ms bar. Twice the window is enough for ordinary text;
    # the wide slice exists only for transforms that SHRINK, and the worst of
    # those is 3:1, so it is taken only when the narrow one really came back
    # too short.
    def precut(factor):
        if len(text) <= factor * (SCAN_HEAD + SCAN_TAIL):
            return text
        return text[:factor * SCAN_HEAD] + "\n" + text[-factor * SCAN_TAIL:]

    narrow = unicodedata.normalize("NFC", precut(2))
    if len(narrow) >= SCAN_HEAD + SCAN_TAIL or len(text) <= 2 * (SCAN_HEAD + SCAN_TAIL):
        text = narrow
    else:
        text = unicodedata.normalize("NFC", precut(PRECUT))
    # A Windows path leaves before the rewrite below can read it. In a path
    # the backslash is a separator and the n, r or t behind it is the first
    # letter of a name, so the rewrite cut "D:\daten\tisch" down to "isch": a
    # decisive marker the prompt never contained, and the full rulebook for a
    # German sentence about a folder. A path says as little about the language
    # around it as any other address does. Only when one of the two prefixes
    # is there at all, so that ordinary text does not pay for the pass.
    if ":\\" in text or "\\\\" in text:
        text = strip_windows_paths(text)
    # A pasted JSON log or an escaped error string contains literal \n, \r and
    # \t two-character sequences. The backslash is not a letter, so "...\nID"
    # tokenises to "nid" and "...\nIt" to "nit", conjuring supporting markers
    # out of ordinary English. Turn the escapes into the whitespace they denote
    # before tokenising.
    text = re.sub(r"\\[nrt]", " ", text)
    # An apostrophe inside a word marks an elision, and the elided spelling is
    # what the marker lists carry: geit's is geits, hesch's is heschs. Removing
    # it joins the halves instead of splitting the word in two. Nothing else
    # depends on it: English "don't" becomes "dont", which is not a marker.
    text = re.sub(r"(?<=\w)['\u2019](?=\w)", "", text)
    # Addresses are stripped AFTER the window is bounded, never before. Doing
    # it first meant every byte of a megabyte paste went through the address
    # scan, which is the whole point of having a window.
    if len(text) <= SCAN_HEAD + SCAN_TAIL:
        return strip_addresses(text)
    # Strip the partial token at each cut with the same character class the
    # tokeniser uses, rather than hunting for a space. A minified file or a
    # base64 blob can contain no space in the whole window, and then a
    # space-based trim leaves the fragment in place.
    #
    # Scanned character by character rather than with an anchored `+$` regex.
    # That pattern is quadratic on the trailing side: at every start offset the
    # engine matches a letter run and then backtracks it away against the
    # anchor, so a 3000-character paste with no letter at the very end costs
    # millions of steps. This hook runs on a timeout, on every prompt, and a
    # pasted blob is the normal case rather than the adversarial one.
    head, tail = text[:SCAN_HEAD], text[-SCAN_TAIL:]
    cut = len(head)
    while cut and _is_word_char(head[cut - 1]):
        cut -= 1
    start = 0
    while start < len(tail) and _is_word_char(tail[start]):
        start += 1
    return strip_addresses(head[:cut] + "\n" + tail[start:])


def word_tokens(text):
    """The letter runs that are words, dropping the ones that are identifier bits.

    The tokeniser splits on digits and on the underscore, so any alphanumeric
    blob is shredded into short letter runs, and short letter runs are what the
    decisive tier is made of. A Kubernetes pod name does this constantly:
    `api-gateway-7d4b9c8f5-itz9q` yields `itz`, which alone injects the whole
    rulebook and spends the session's single full injection, so the genuinely
    Bernese question that follows gets only the checklist. Measured over random
    pastes, this was the dominant remaining false positive: a base64 blob fired
    it. The rates are not quoted: nothing
    here reproduces them, they depend on a blob length nobody recorded, and
    three numbers in the README went stale in exactly that way.

    A GLUE character never separates two letters inside a word of running
    prose, in any of the languages this has to survive. It only happens inside
    an identifier, a hash, a path or an encoded blob. So a letter run touching
    one on either side is not a word and does not vote. Ordinary punctuation is
    left alone, because prose does use it: "Wo-n-i" must still tokenise.

    Case is preserved. The caller needs it: an all-caps NID is an acronym and a
    lower-case nid is the Bernese negation, and lowercasing here threw away the
    only evidence that tells them apart.
    """
    return [m.group() for m in word_matches(text)]


# What can precede a word and still leave it sentence-initial. A capital there
# is the orthography, not a signal, so a WEAK marker written "Chum" at the start
# of a Bernese sentence has to keep counting.
#
# Openers as well as closers. The first version held only closing punctuation,
# which is the wrong half: a sentence does not begin after a closing quote, it
# begins after an OPENING one. «Chum mer wei das luege.» went silent, and so did
# the same sentence as a markdown bullet or a blockquote, which is how half the
# prompts in a chat client are actually written.
SENTENCE_END = frozenset(".!?:;\"'»«„“”‹›()[]…\n\r-*>•\u2013\u2014")
# The "\n" and "\r" in that set are unreachable, deliberately and permanently:
# the walk below consumes whitespace before it tests membership, so a break is
# answered by the branch under it and never by the set. Do not "revive" them by
# returning True on the first line break, which is what round 22 did; that made
# every row of a pasted table sentence-initial. Removing them from the set
# instead would be a lie about what ends a sentence, so they stay, documented.
#
# What sentence_initial answers when a line break, and nothing stronger, put
# the token at the start of a line. Truthy, so it still reads as "yes, a
# boundary"; distinguishable from True, so the one caller that must not trust a
# bare line break can tell the two apart. A str rather than a bool subclass, so
# that `is True` means exactly what it says.
LINE = "line"


def word_matches(text):
    """word_tokens, but as match objects, so the caller can see the position."""
    return [m for m in TOKEN_RE.finditer(text)
            if not (m.start() and text[m.start() - 1] in GLUE)
            and not (m.end() < len(text) and text[m.end()] in GLUE)]


def sentence_initial(text, start):
    """True, LINE, or False for what precedes a token.

    True: nothing at all, or sentence-ending punctuation. A capital there is
    orthography and nothing else, so the marker counts.

    LINE: only a line break, with the previous line ending in an ordinary
    character. That is a boundary in prose, which is why "Hallo\\nChum mer wei
    das luege." has to fire. It is ALSO the first thing on every row of a
    table, every entry of a list, every line of a log and every turn of a
    pasted chat transcript, where the capital is a surname or a German noun and
    not a sentence at all. Returning it separately lets the caller ask for
    corroboration there and nowhere else; returning plain True fired the gate
    on a pasted CSV of surnames (Cha, Modi, Witt).

    The walk still consumes the break, so a line that follows a "?" or a ":"
    answers True through SENTENCE_END as before: the sentence really did end.
    """
    i = start - 1
    line_break = False
    while i >= 0 and text[i].isspace():
        if text[i] in "\n\r":
            line_break = True
        i -= 1
    if i < 0 or text[i] in SENTENCE_END:
        return True
    return LINE if line_break else False


def is_dialect(text):
    """Return (fire, certain).

    `certain` is True only when a decisive marker was seen. A match carried by
    supporting markers alone still injects, because the cost of being wrong is
    a conditional instruction the model ignores, but it gets the short
    checklist rather than the full rulebook and does not consume the session's
    one full injection. That caps what any residual collision can cost: three
    supporting markers in one English sentence ("run the AUT suite, check the
    modi list with Ching") is 3 KB, not 11 KB, and the next genuinely Bernese
    prompt in that session still gets the whole thing.
    """
    window = scan_window(text)
    matches = word_matches(window)

    def needs_no_excuse(m):
        """True when the token is written the way the Bernese word is written.

        Either it is not one of the case-sensitive markers at all, or it is and
        it is in lower case. Nothing about its position is being appealed to.
        """
        token = m.group()
        return token.lower() not in CASED or token == token.lower()

    def counts(m):
        """False when a case-sensitive marker was not written like the word.

        Its collision is with an acronym or a German noun, and both of those
        are capitalised where the Bernese word is not: NID, GSI, GHA, MYS,
        Gly, ITZ, "im Gange", "zwei Modi", "Minister Modi". A capital at the
        start of a sentence is orthography rather than evidence, so that one
        still counts. LINE rather than True when the only thing that made it
        sentence-initial was a line break; see accepted().
        """
        token = m.group()
        if needs_no_excuse(m):
            return True
        if token != token.capitalize():
            return False
        return sentence_initial(window, m.start())

    def is_marker(token):
        return (token in DECISIVE or token in SUPPORTING
                or prefixed(token) or suffixed(token))

    # Corroboration for the line-break rescue, and for nothing else. A capital
    # after a line break is a sentence boundary in prose, and it is ALSO the
    # first thing on every row of a table, every entry of a list, every line of
    # a log and every turn of a pasted chat transcript, where it is a surname
    # or a German noun. What separates the two is that Bernese running on after
    # a line break brings a marker that needs no excuse at all: "Hallo\nChum mer
    # wei das luege." has luege, "Guete Tag\nChum, mir luege." has the same, and
    # a CSV of the surnames Cha, Modi and Witt has nothing. So the line-break
    # rescue is allowed only when the prompt already contains one lower-case
    # marker. Without it that CSV fired the gate, and so did a Slack transcript,
    # a timestamped log and a bare list of reviewer names.
    grounded = any(needs_no_excuse(m) and is_marker(m.group().lower())
                   for m in matches)

    def accepted(m):
        verdict = counts(m)
        return verdict is True or (verdict == LINE and grounded)

    if any((m.group().lower() in DECISIVE or prefixed(m.group().lower())
            or suffixed(m.group().lower())) and accepted(m) for m in matches):
        return True, True
    matched = {m.group().lower() for m in matches
               if m.group().lower() in SUPPORTING and accepted(m)}
    # Two distinct markers, or three if every one of them also reads as
    # ordinary non-Bernese text. Both halves are needed: without the count, one
    # token decides a prompt; without the weak rule, "the GHA workflow and the
    # DynamoDB GSI" is two.
    need = MIN_WEAK_ONLY if matched <= WEAK else MIN_SUPPORTING
    return len(matched) >= need, False


def expand(path):
    """Path(path).expanduser(), without letting it take the hook down.

    expanduser() does not raise OSError when it cannot resolve a "~user"
    prefix, it raises RuntimeError, which is not caught by any guard written
    around filesystem errors. A single environment variable set to "~someone"
    therefore escaped every try block and killed the hook for the whole
    session, silently, on a machine where that user does not exist. The
    unexpanded path is a better answer than no hook at all.
    """
    try:
        return Path(path).expanduser()
    except (OSError, RuntimeError, ValueError):
        return Path(path)


def unresolved(path):
    """True when a leading ~ survived expansion, so the path is not a path.

    expand() falls back to the literal string when "~someone" cannot be
    resolved, which keeps the hook alive but leaves a name beginning with a
    tilde. Handing that to mkdir(parents=True) does not fail: it creates a
    directory literally called "~someone" in whatever directory the hook
    happens to have been started from, which for a prompt hook is the user's
    project. Silently, on every prompt.
    """
    return str(path).startswith("~") or not Path(path).is_absolute()


def config_dir():
    """Where session state lives, or None if there is nowhere sensible.

    None rather than a guess. Every caller already has to cope with the state
    directory being unusable, because it can be read-only or full, and a
    littered project directory is a worse failure than losing the once-per-
    session budget for one session.
    """
    explicit = os.environ.get("CLAUDE_CONFIG_DIR")
    if explicit:
        candidate = expand(explicit)
        return None if unresolved(candidate) else candidate
    home = os.environ.get("HOME")
    if not home:
        try:
            home = os.path.expanduser("~")
        except (OSError, RuntimeError, ValueError):
            return None
    if not home or unresolved(home):
        return None
    return Path(home) / ".claude"


def rulebooks(here):
    """Return (primary, overlays).

    Split on purpose: an overlay alone is not a rulebook. If the primary cannot
    be read, the session must fall back to the checklist rather than shipping a
    personal overlay with no rules around it, and must not be marked as served.

    BERNDEUTSCH_RULES *replaces* the bundled rulebook rather than stacking on
    top of it, because the two spelling systems contradict each other and
    handing the model both produces worse output than handing it neither.
    BERNDEUTSCH_IDIOLECT is an overlay and is always appended, since personal
    corrections refine whichever system is in use.
    """
    found, seen = [], set()

    def add(path):
        if not path:
            return
        p = expand(path)
        try:
            if not p.is_file():
                return
            key = p.resolve()
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            found.append(p)

    override = os.environ.get("BERNDEUTSCH_RULES")
    if override:
        add(override)
    else:
        add(here.parent / "rules" / "schrybwys.md")
        add(here.parent.parent / "rules" / "schrybwys.md")
    primary = found[0] if found else None

    found.clear()
    seen.clear()
    add(os.environ.get("BERNDEUTSCH_IDIOLECT"))
    try:
        cfg = config_dir()
        for overlay in sorted(cfg.glob("projects/*/memory/berndeutsch-schrybwys.md")
                              if cfg else []):
            add(overlay)
    except OSError:
        pass
    return primary, list(found)


def lookup_tool(here):
    cfg = config_dir()
    places = [here.parent / "scripts" / "bdw"]
    if cfg:
        places.append(cfg / "scripts" / "bdw")
    for candidate in places:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
        except OSError:
            continue
    return None


# This string is not MIT like the code around it. It is a short copy of the
# rulebook in rules/, the grammar points that follow the Alemannic Wikipedia
# article included, and it is under the licence of rules/: CC BY-SA 4.0,
# attributed as "Bärndütschi Schrybwys, github.com/sapn95/berndeutsch-for-ai".
# LICENSE, NOTICE and the README say the same, and scripts/selftest.py fails
# when one of them stops saying it.
CHECKLIST = """Quick checklist:
- closed i -> y (Zyt, schrybe, gsy, blybe, wyt); open i stays i (Schritt, lige);
  long open i is ii (viil, Riis)
- Zwielaut ie/ue/üe, never iä/uä/üä (Bier, guet, wüescht, Bueb, müed)
- unstressed e stays e, no Ä-inflation (Gipfeli, Meiteli, Bibeli)
- äu/eu becomes öi (Höi, tröime, nöi, Fröid)
- the PREFIX ein- becomes ii-: iichoufe, iiladig, iiheimisch. The prefix ONLY:
  the indefinite article is e/es/en/ne (e Ma, es Chind, wi ne Chüngu), never i,
  which is the preposition «in». The numeral is eis.
- velarisation, the other defining sound change: nd becomes ng. Ching (Chind),
  angers (anders), mitenang (miteinander), gsung (gsund).
- the numeral TWO has three genders and they agree with the noun: zwe Manne
  (m), zwo Froue (f), zwöi Ching (n). Never zwöi for all three. zwee is a
  listed variant of zwe.
- short verbs take an umlaut in the PLURAL: mir göh, mir stöh, mir tüe, mir
  chöme. Never mir goh or mir stoh. Written st, not scht: the sp/st rule below
  applies, and schtöh is the same word in the other system.
- possessives decline: the dative is mim (m/n), mire (f), myne (pl) — i mim
  Gedächtnis, mit mire Frou, vo myne Chind. mys and myni are nominative and
  accusative. mit/vo/bi are always dative; i/uf/a are dative for a location and
  accusative for a direction, as in German.
- ds = article "das" (ds Modul); z = preposition "zu" (z Bärn, z tüe)
- l-vocalisation, three cases and the boundary is where mistakes happen:
  (1) a single l BEFORE A CONSONANT or AT THE END OF A WORD becomes u: aut,
  Gäud, viu, schnäu, Chüngu; (2) a double ll becomes u even
  between vowels: wölle gives wöue, alli gives aui; (3) a single l BETWEEN TWO
  VOWELS stays l: hole, Zahle, male. In a compound the parts keep their own
  answer: Check-lischte keeps the l because it starts the second part.
  Where u + l would give a double u, keep the l.
- LEXICAL EXCEPTIONS BEAT THE RULES. Regel gives Reglä, NOT Regu. There is no
  deriving that; it is the word. Where a word is known, the word wins.
- do NOT invent a compound or a form. If you have not seen the whole word, say
  the parts separately, or use the loanword with its own spelling: Rulebook.
- sp/st in Anlaut stay sp/st (starch, Stei, verstecke); inside a word scht/schp
  (luschtig, Wäschpi, Poscht)
- LOANWORDS KEEP THEIR ORIGINAL SPELLING and none of the sound rules above run
  over them: Test not Tescht, Session not Sässion, Update not Updäjt, Handy,
  Router, Software, Commit, Release, Repository. Respelling an English word to
  match how it is said invents a spelling that exists nowhere. The test is
  origin, not familiarity: Poscht is native and follows the ear, Blog-Post is
  not.
- no preterite, use the perfect (mir sy ggange); pluperfect is a double perfect
- negation nid/nit, NEVER nöd, and no other Zurich or Basel forms
- itz (not jetz), louf (not Lauf), chlepfe (not chlöpfe), suber (not sufer)
- be CONSISTENT within one text, that is the golden rule"""


def is_rulebook(body):
    """Whether a file's contents can serve as a rulebook.

    Not merely non-empty: DECODABLE. read_text(errors="replace") turns a PDF or
    a .docx into U+FFFD, which is truthy, so a binary file passed the old test,
    was injected as mojibake, and marked the session served. One replacement
    character in twenty is the line between a file with an odd character in it
    and a file that is not text at all.

    One function, because the emit path and the fallback path each had their own
    version of this test and they disagreed: the first rejected a binary
    rulebook and the second still called it readable.
    """
    return bool(body.strip()) and body.count("\ufffd") * 20 < len(body)


def build_context(here, first_time, served):
    out = [
        "<berndeutsch-schrybwys>",
        "The user's message appears to be Bärndütsch (Bernese German). If it is,",
        "reply in Bärndütsch using the house style below, NOT a generic Swiss",
        "German. If the message is actually German or English, ignore this block.",
        "",
    ]

    emitted = False
    if first_time:
        primary, overlays = rulebooks(here)
        if primary:
            try:
                body = primary.read_text(encoding="utf-8", errors="replace")
            except OSError:
                body = ""
            # An empty or unreadable rulebook is not a rulebook. Treating it as
            # one would mark the session served and leave the user with neither
            # the rules nor the checklist for the rest of it.
            if is_rulebook(body):
                out.append(body)
                emitted = True
        if emitted:
            for overlay in overlays:
                try:
                    extra = overlay.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if extra.strip():
                    out.append(extra)
            out.append("")
    if not emitted:
        # Also the path taken when no rulebook file was found or none could be
        # read. Claiming the full rulebook "was already loaded" would be a lie
        # in that case, so the checklist stands on its own wording.
        #
        # The bundled checklist is the schriftsprach-nah system. Emitting it to
        # someone who set BERNDEUTSCH_RULES precisely to replace that system
        # would hand them the rulebook they opted out of, on every prompt after
        # the first. Point at their own file instead.
        override = os.environ.get("BERNDEUTSCH_RULES")
        primary, _ = rulebooks(here)
        readable = False
        if primary:
            try:
                readable = is_rulebook(primary.read_text(encoding="utf-8",
                                                         errors="replace"))
            except OSError:
                readable = False
        # Same test as the emit path. An existing but empty or unreadable file
        # would otherwise produce an injection that names a rulebook and
        # contains no rules.
        if override and readable:
            out.append(f"Follow the rulebook at {primary}, which is in force for")
            out.append("this user and replaces any default Bernese spelling system.")
        else:
            # Including the case where BERNDEUTSCH_RULES points at a path that
            # does not exist. Pointing the model at a file that is not there
            # would leave it with no rules whatsoever, which is worse than the
            # default checklist it opted out of.
            out.append(CHECKLIST)
        if served:
            # Only true when the full rulebook actually went out earlier. Since
            # round 5 a supporting-only match also lands here with first_time
            # False, and saying "loaded earlier" there would be a fresh lie.
            out.append("(The full rulebook was loaded earlier in this session.)")
        out.append("")

    bdw = lookup_tool(here)
    if bdw:
        out += [
            "Word choice: when unsure whether a word or idiom is genuinely",
            f"Bärndütsch, run `{bdw} <wort>` (berndeutsch.ch lookup) instead of",
            "improvising. No exact entry means it is not a dialect headword, so a",
            "High-German loanword or a rephrase is more honest than an invented form.",
        ]
    out.append("</berndeutsch-schrybwys>")
    return "\n".join(out), emitted


def session_marker(session_id):
    """Path of this session's state file, or None if state cannot be kept."""
    if not isinstance(session_id, str) or not session_id:
        return None
    # Truncate FIRST. Substituting over the whole value and then keeping 128
    # characters cost 626 ms on a 10 MB session id, to produce the same 128.
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id[:128])
    cfg = config_dir()
    if cfg is None:
        # Nowhere sensible to keep state. The turn still gets its rules; it just
        # cannot remember that it did, which costs the once-per-session budget
        # and nothing else.
        return None
    state_dir = cfg / "cache" / "berndeutsch-gate"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return state_dir / safe


# Dialect turns before the full rulebook is sent again. A session that has run
# long enough to reach this has almost certainly been compacted at least once,
# and 11 KB every REFRESH_AFTER turns is far cheaper than the model quietly
# reverting to a generic Swiss German. Not a clock: an idle session that resumes
# needs the rules no more than a busy one that has said nothing.
REFRESH_AFTER = 25


def read_marker(marker):
    """(served, dialect turns since the full rulebook last went out).

    The file used to be empty and its mere existence meant served. An empty or
    unparseable one still does, so a session started under an older version
    keeps its budget instead of getting the rulebook twice in a row.
    """
    if not marker or not marker.exists():
        return False, 0
    try:
        # Clamped. int() accepts "-1000000", "+26", "2_4" and Arabic-Indic
        # digits, and a negative value disabled the refresh for the rest of
        # the session while a large one triggered it on the next turn.
        raw = int(marker.read_text(encoding="utf-8").strip() or 0)
        return True, max(0, min(raw, REFRESH_AFTER))
    except (OSError, ValueError):
        return True, 0


def write_marker(marker, since, served):
    """Record the count. Only writes once the rulebook has actually gone out.

    Returns whether the count is now on disk. It matters: if the write fails on
    the turn a refresh fires, the count stays at REFRESH_AFTER and the NEXT
    turn refreshes too, and every turn after that. A read-only config
    directory turned an 11 KB injection every 25 turns into one every turn.
    Before the refresh existed a failed write cost one extra injection in the
    whole session, so swallowing the error was harmless; it is not now.
    """
    if not served:
        return False
    try:
        marker.write_text(str(since), encoding="utf-8")
        return True
    except OSError:
        return False


def sweep(state_dir):
    try:
        cutoff = time.time() - 14 * 86400
        for stale in state_dir.iterdir():
            if stale.is_file() and stale.stat().st_mtime < cutoff:
                stale.unlink()
    except OSError:
        pass


def main():
    try:
        # Read bytes and decode explicitly: sys.stdin goes through the locale
        # wrapper, and under a non-UTF-8 locale every umlaut in the prompt would
        # arrive mangled or raise.
        raw = sys.stdin.buffer.read()
        payload = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return 0
    if "[hd]" in prompt.lower():
        return 0

    fire, certain = is_dialect(prompt)
    if not fire:
        return 0

    here = Path(__file__).resolve().parent
    marker = session_marker(payload.get("session_id"))
    served, since = read_marker(marker)
    # A session is not a context window. The full rulebook goes in once and the
    # checklist afterwards, which assumes the first injection is still in front
    # of the model -- and after a compaction it is not. A nine-hour session in
    # this repository degraded exactly that way: wrong l-vocalisation and
    # invented compounds, with the hook firing correctly on every turn and
    # sending 3 KB that no longer had 11 KB behind it. So the budget refreshes.
    first_time = certain and (not served or since >= REFRESH_AFTER)
    context, emitted = build_context(here, first_time, served)

    # Mark the session only once the rulebook has actually been emitted. An
    # unreadable rulebook would otherwise burn the one full injection and leave
    # every later prompt in the session with the short checklist alone.
    if marker:
        try:
            # The count is what the next turn reads. Reset when the rulebook
            # actually went out, incremented otherwise; a turn that emitted
            # nothing must not age the session towards a refresh it does not
            # need, and an unreadable rulebook must not burn the budget.
            stored = write_marker(marker, 0 if emitted else since + 1,
                                  served or emitted)
            if emitted and served and not stored:
                # A refresh whose reset did not reach disk would fire again on
                # the next turn, and every turn after it. Nothing can be done
                # about the write, so at least do not compound it: the sweep
                # below is skipped and the failure is left visible in the
                # count rather than papered over.
                pass
            if emitted:
                # Once a session, not once a turn. sweep() stats every file in
                # the state directory, which is linear in the 14-day backlog:
                # 5000 stale markers cost 73 ms a turn against a flat 36.
                sweep(marker.parent)
        except OSError:
            pass

    payload_out = json.dumps(
        {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}},
        ensure_ascii=False,
    )
    # Writing through a buffer that is not UTF-8 would truncate the JSON
    # mid-string and hand the model a parse error instead of a rulebook.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.stdout.write(payload_out)
    return 0


if __name__ == "__main__":
    code = 0
    try:
        code = main()
    except Exception:
        # A hook that crashes disrupts every prompt the user submits.
        code = 0
    try:
        sys.stdout.flush()
    except Exception:
        pass
    # os._exit skips interpreter shutdown, which is where a closed stdout would
    # otherwise print "Exception ignored in: <_io.TextIOWrapper>" to stderr and
    # turn a harmless broken pipe into visible noise on every prompt.
    os._exit(code)
