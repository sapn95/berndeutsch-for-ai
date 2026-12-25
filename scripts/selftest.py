#!/usr/bin/env python3
"""selftest — the regression suite for the hook, bdw and bd-corpus.

Every check here exists because the behaviour it asserts was broken at least
once, usually by a fix for something else. Three of them were shipped and only
caught a review round later:

  * a filter meant to drop bare reflexive markers dropped the real headwords
    «öppis» and «öpper», so bdw reported two core Bernese words as nonexistent
  * score() started lowercasing its input while three markers kept their
    capitals, so those markers silently stopped counting
  * a marker list gained `gange`, which is the ordinary German "im Gange", so
    a German sentence pulled in the full rulebook

    scripts/selftest.py            # everything that needs no network
    scripts/selftest.py --online   # also: bdw against berndeutsch.ch, and the
                                   # measurements NOTICE quotes re-verified
                                   # against the source PDF (needs pdftotext)

Exit code 0 if every check passes, 1 otherwise. Network checks are opt-in
because a volunteer-run dictionary should not be hit by a test loop. A lookup
that cannot reach the site is reported as SKIPPED and does not fail the run: a
network that is down must never look like a repository that is broken.
"""

import argparse
import ast
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "berndeutsch_gate.py"

FAILURES = []
# Checks that could not be run rather than checks that failed. A network that
# is down must never look like a repository that is broken.
SKIPPED = []


def check(name, ok, detail=""):
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not ok:
        FAILURES.append(name)
    return ok


def fastest(fn, rounds=5):
    """The cheapest of `rounds` runs, in milliseconds.

    A single timing measures the machine's mood as much as the code. The
    minimum is the only summary statistic here that is not inflated by another
    process getting the core, which matters because these budgets were once
    loose enough to be load-dependent and are no longer.
    """
    best = float("inf")
    for _ in range(rounds):
        start = time.perf_counter()
        fn()
        best = min(best, (time.perf_counter() - start) * 1000)
    return best


# A number followed by a percent sign. Possessive on purpose: the obvious
# r"\d+(\.\d+)?%" backtracks over every digit of a long run that is not
# followed by a sign, which is the quadratic-regex class this repository has
# shipped three times in the hook itself. Requires python 3.11, which is
# what CI pins and what the README states as the floor.
PERCENTAGE = re.compile(r"\d[\d.]*+%")

# What the calibration below measured when the per-shape costs were recorded.
# Both were taken in one pass on an idle machine, and both were READ OUT OF
# THIS FILE rather than measured by a script beside it: the first attempt
# recorded 2.9 ms for a reference the suite measures at 20.7, because the
# recording script's umlaut literal was precomposed and this file's is not.
# The set before that was taken while a mutation run held every core, so
# every number came out about twice its real cost and the 4x budgets were
# really 8x.
CALIBRATION_MS = 20.7


def calibrate():
    """How much slower this machine is than the one the costs were recorded on.

    Deliberately NOT a call into the hook. A reference the hook can slow down
    would absorb exactly the regression it is here to expose: every shape would
    move, the ratio would not, and the budgets would follow the defect upwards.
    NFC and a word split over a fixed blob use the same two library primitives
    the window does, and no repository code at all.

    The blob is NON-ASCII on purpose. Over "a" * 400_000 CPython's NFC
    short-circuits and hands back the same object in a tenth of a microsecond,
    so the reference was 100% a regex measurement while the three most
    expensive shapes are NFC-dominated. A decomposed umlaut gives NFC actual
    work to do, which is the point of having it in the reference at all.
    """
    import unicodedata
    blob = "a\u0308" * 200_000

    def work():
        unicodedata.normalize("NFC", blob)
        re.findall(r"[^\W\d_]+", blob)

    # Never below 1.0: on a machine faster than the recording one the budgets
    # stay as recorded rather than tightening into noise.
    return max(1.0, fastest(work) / CALIBRATION_MS)


def system_dictionaries():
    """The system word lists that exist here, which on CI is none of them."""
    return [p for p in (Path("/usr/share/dict/words"), Path("/usr/share/dict/web2"))
            if p.exists()]


def _in_dictionaries(word):
    """Whether a word appears in a system word list, when there is one."""
    for path in (Path("/usr/share/dict/words"), Path("/usr/share/dict/web2")):
        try:
            body = path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if f"\n{word.lower()}\n" in body:
            return True
    return False


def listed_markers(source, name):
    """The words in the hook's NAME frozenset literal, read out of the source.

    None if the literal is no longer written the way this expects, because
    `source.split(prefix, 1)[1]` raises IndexError the moment a marker set is
    renamed or its literal reformatted, which aborts the whole group and every
    group after it. Reading a claim out of a source file is a thing that can
    fail, and it has to fail as one check.
    """
    parts = source.split(f'{name} = frozenset("""', 1)
    if len(parts) < 2:
        return None
    return parts[1].split('"""')[0].split()


def last_line(*streams):
    """The most useful line of whatever the hook said before it died.

    `.strip().splitlines()[-1]` raises IndexError on an empty string, and a
    hook killed by a signal exits non-zero having written nothing at all. The
    guard that reports the crash would then crash in the same way it was added
    to prevent, aborting the suite and hiding every check after it.
    """
    for stream in streams:
        lines = (stream or "").strip().splitlines()
        if lines:
            return lines[-1][:120]
    return "non-zero exit, and nothing on stderr"


def load(path):
    """Import a module from a path, extension or not.

    bdw and bd-corpus are installed as extensionless commands, so the ordinary
    file-suffix import machinery does not find them.
    """
    name = "bd_" + path.name.replace("-", "_").replace(".py", "")
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def run_hook(prompt, session, config_dir):
    """Feed one prompt through the hook exactly as Claude Code does.

    The two override variables are stripped from the child environment, the
    same way install.py strips them for its own self-test. A maintainer who
    actually uses this hook has BERNDEUTSCH_IDIOLECT pointing at a personal
    overlay, and a suite that inherits it measures that maintainer's machine
    rather than the repository: the injected sizes change, and a broken
    bundled rulebook can be masked by a working private one.
    """
    env = {k: v for k, v in os.environ.items()
           if k not in ("BERNDEUTSCH_RULES", "BERNDEUTSCH_IDIOLECT")}
    env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    payload = json.dumps({"session_id": session, "prompt": prompt})
    proc = subprocess.run([sys.executable, str(HOOK)], input=payload,
                          capture_output=True, text=True, env=env, timeout=30)
    if proc.returncode != 0:
        return None, proc.stderr
    out = proc.stdout.strip()
    if not out:
        return "", ""
    return json.loads(out)["hookSpecificOutput"]["additionalContext"], ""


# Prompts that MUST pull in the rules, and why each one is here.
FIRES = [
    ("Chasch mer säge öb das guet isch?", "-sch verb form"),
    ("Hoi zäme, chöit dihr mir hälfe?", "2nd person plural, the polite form"),
    ("I ha das gseh u ha nüt gseit.", "everyday participles"),
    ("Mir sy geschter ggange.", "doubled participle, the prescribed spelling"),
    ("Er het das nid gha.", "three weak markers, all collision-prone"),
    ("Chum mer wei das luege.", "supporting only, one strong"),
    ("Das isch aues viu z schnäu gange.", "l-vocalisation"),
    ("Weisch no wo mir das gmacht hei?", "mixed"),
    ("I ha kei Zyt gha für das.", "3-letter markers in real prose"),
    ("Itz simer parat.", "short sentence, one decisive marker"),
    # Auxiliary plus negation is the commonest two-marker shape in the
    # language. Requiring three weak markers silenced it for a whole round.
    ("Das het nid klappt.", "het + nid, the commonest pair"),
    ("Er het nid welle.", "het + nid again"),
    ("Hallo\nChum mer wei das luege.", "weak marker capitalised after a line "
     "break, grounded by luege"),
    # The other side of the Windows path rule below. Escaped line breaks in a
    # pasted string are not a path, however many of them one chunk holds: a
    # rule that took two backslashes for a path silenced this one, whose only
    # marker stands between them.
    ('"Hallo\\nisch\\nguet"', "escaped line breaks around the only marker"),
    ('"Q:\\nIsch das guet?"', "a one-letter label and an escaped line break "
     "are no drive"),
    ('"Q:\\r\\nIsch das guet?"', "nor is the label with the line end of a "
     "file from Windows behind it"),
    ('Übersetz das: Q:\\"Isch das wahr?\\"', "nor with an escaped quote"),
    # Escaped twice, as a string inside a string is: the pair of backslashes
    # stands behind the end of a sentence, which is where a line break stands.
    ('"Danke.\\\\n\\\\nChasch das mache?"', "an empty line escaped twice is no "
     "share"),
    # Only the path goes, and what stands next to it is text. The first version
    # of the path rule blanked the whole chunk, and all of these were silent.
    ("I ha d Datei uf D:\\daten\\plan. Itz wott i witer.",
     "the full stop behind a path ends the sentence"),
    ("Das ligt uf \\\\server\\share\\doku. Itz bruuche mer no d Rächt.",
     "the same behind a share"),
    ('{"path":"C:\\\\daten\\\\plan","text":"Chasch mer hälfe?"}',
     "the field behind a path, in a JSON line without spaces"),
    ('{"text":"Siehe C:\\\\daten\\\\plan\\nChasch mer hälfe?"}',
     "the line behind a path, in an escaped string"),
    ("<path>C:\\daten\\plan</path><text>Chasch mer hälfe?</text>",
     "the element behind a path, in XML"),
    ("[C:\\daten\\plan]Chasch mer hälfe?", "a word behind a path in brackets"),
    # This one never went silent. It would if the brace were left behind.
    ('{"path": "C:\\\\daten\\\\plan.txt"} Itz wott i witer.',
     "a sentence behind an object with a path in it"),
]

# Prompts that MUST stay silent. Every one of these fired at some point.
SILENT = [
    ("Update the GHA workflow and the DynamoDB GSI projection.", "gha + gsi"),
    ("The KEI report and the Lustre NID mapping both need review.", "kei + nid"),
    ("Stop nit-picking the AUT suite configuration.", "nit + aut"),
    ("Filter rows where country is MYS and residue is Gly.", "mys + gly"),
    ("Die Migration ist noch im Gange, bitte warte damit.", "German 'im Gange'"),
    ("Es gibt zwei Modi, und die Migration ist noch im Gange.", "modi + gange"),
    ("GET /api/het/modi returns 500", "het + modi from a URL path"),
    ("Refactor het_parser and the modi enum in the Go service.", "snake_case het"),
    ("Prime Minister Modi met spokesman Geng Shuang in Beijing.", "two surnames"),
    ("kubectl logs api-gateway-7d4b9c8f5-itz9q shows a 502, what now?",
     "pod-name hash yielding itz"),
    ("Why is worker-58f7b6d4c9-zyt8k stuck in Pending?", "pod-name hash: zyt"),
    ("Pod checkout-6c8f4d9b7-viu2x keeps CrashLoopBackOff.", "pod-name hash: viu"),
    ("Please refactor this function and add a unit test.", "plain English"),
    ("Kannst du mir bitte die Konfiguration erklären?", "plain German"),
    ("git commit -m 'fix' && git push origin main", "bare git twice"),
    # The escapes must conjure enough markers to actually fire when the
    # normalisation is removed, or the case proves nothing. The first version
    # used "\\nID" and "\\nItem 3": the second tokenises to NITEM, not nit, so
    # exactly one weak marker was ever conjured and the case passed with the
    # normalisation deleted. Both of these fail without it, verified.
    ('Parse the log line "error\\nID mismatch\\nIt failed" in the modi table.',
     "escaped \\n conjuring nid + nit, three weak with modi"),
    ('Parse the TSV header "name\\tuet\\tvalue" from the export.',
     "escaped \\t conjuring the decisive marker tuet"),
    # Windows paths. The backslash is no glue character, so the components
    # voted, and the escape rule above cut the first letter off every component
    # that starts with n, r or t: \tisch was read as isch and \ritz as itz.
    # Each of these pulled the full rulebook into a German or English turn.
    ("cd D:\\daten\\tisch\\plan und starte den Import",
     "Windows path: \\tisch read as the decisive marker isch"),
    ("Open C:\\hotels\\ritz\\menu please", "Windows path: \\ritz read as itz"),
    ("Please list C:\\projects\\isch\\notes",
     "Windows path: a component that is a marker"),
    ("Copy \\\\fileserver\\share\\tisch to the new host", "the same on a share"),
    ('Set "path": "C:\\\\daten\\\\tisch" in the config',
     "the same path as JSON writes it"),
    # And with something next to the path, which is read while the path is not.
    ('{"path":"C:\\\\daten\\\\tisch\\\\ritz","text":"Die Datei fehlt."}',
     "a path in a JSON line without spaces"),
    ("C:\\hotels\\ritz\\menu;D:\\projects\\isch\\notes;Die Datei fehlt.",
     "two paths in a CSV line"),
    # Behind an escaped line end the letter of the drive did not stand alone,
    # and this one went on firing.
    ('{"text":"Siehe\\nC:\\\\daten\\\\tisch\\nDie Datei fehlt."}',
     "a path on a line of its own in an escaped string"),
    ("procs memory swap io system cpu r b swpd free buff si so bi bo",
     "vmstat column headings si/so"),
    # The base64 alphabet uses / and +, so a blob is shredded into short letter
    # runs exactly as a pod-name hash is.
    ("Decode the blob YWJj/itZ+Zm9v and tell me what it is.", "base64 / and +"),
    ("Frei-heit und Sicher-heit sind wichtig.", "hyphenated German -heit"),
    ("Der Heit-Algorithmus ist langsam.", "the surname Heit"),
    ("Modi and Geng both attended the summit.", "surname at sentence start"),
]


def hook_checks(tmp):
    print("hook: marker tiers")
    gate = load(HOOK)
    check("WEAK is a subset of SUPPORTING", gate.WEAK <= gate.SUPPORTING,
          str(sorted(gate.WEAK - gate.SUPPORTING)))
    check("the two tiers do not overlap", not (gate.DECISIVE & gate.SUPPORTING),
          str(sorted(gate.DECISIVE & gate.SUPPORTING)))
    check("every marker is lowercase",
          all(m == m.lower() for m in gate.DECISIVE | gate.SUPPORTING))
    # A marker with an uppercase letter can never match, because is_dialect()
    # lowercases before testing. bd-corpus shipped exactly that bug.
    check("no marker is a single character",
          all(len(m) > 1 for m in gate.DECISIVE | gate.SUPPORTING))
    # Leaving too few non-weak markers would make the whole supporting tier
    # need three markers, silently, which no single check would catch.
    check("the supporting tier keeps some non-weak markers",
          len(gate.SUPPORTING - gate.WEAK) >= 8,
          f"{len(gate.SUPPORTING - gate.WEAK)} non-weak")
    check("CASED contains only real markers",
          gate.CASED <= (gate.DECISIVE | gate.SUPPORTING),
          str(sorted(gate.CASED - (gate.DECISIVE | gate.SUPPORTING))))
    # A frozenset silently swallows a repeated word, so the same marker can be
    # listed twice in the source and nothing notices. Harmless in itself, but it
    # is the visible symptom of a list edited without reading it, which is how
    # `wei` came back after being removed for colliding with a name.
    source = HOOK.read_text(encoding="utf-8")
    for name in ("DECISIVE", "SUPPORTING", "WEAK"):
        listed = listed_markers(source, name)
        if not check(f"{name} is still a readable frozenset literal",
                     listed is not None):
            continue
        dupes = sorted({w for w in listed if listed.count(w) > 1})
        check(f"no marker is listed twice in {name}", not dupes, str(dupes))

    # The two derivations, checked as rules rather than as examples. A list of
    # twins can forget one; these cannot, so what has to be checked is that the
    # derivation is wired in at all.
    # WEAK is not propagated through velarised(), and that is the decision
    # rather than an oversight: velarisation destroys the German collision that
    # made the source collision-prone in the first place. Pinned, because two
    # reviewers in a row have read the comment above the derivation and filed
    # the asymmetry as a defect.
    escaped = sorted(gate.velarised(gate.WEAK) - gate.WEAK)
    check("a velarised twin does not inherit collision-proneness", escaped,
          f"{escaped} are supporting but not collision-prone")
    for twin in escaped:
        if not system_dictionaries():
            # ubuntu-latest ships neither list, so this check passed for every
            # word on CI: an absent word list looked exactly like an absent
            # word. Unknown is reported as skipped, never as passed.
            SKIPPED.append(f"«{twin}» against the system word lists: none present")
            print(f"  skip  «{twin}» against the system word lists  none present")
            continue
        check(f"and {twin!r} has no German or English reading to collide with",
              not _in_dictionaries(twin), "checked against the system word lists")

    check("velarised twins are derived, not listed",
          "mitenang" in gate.DECISIVE and "mitenand" in gate.DECISIVE,
          "nd -> ng, from the rulebook's own rule")
    check("a participle behind a separable prefix is matched",
          gate.prefixed("zuegmacht") and gate.prefixed("ufgschribe")
          and not gate.prefixed("ufxyz"),
          "the perfect is the only past tense the language has")

    # A rule that GENERATES markers has to be checked on what it generates,
    # because there is no list left to read. One combination, "agha", was an
    # English word (an Ottoman title) and was decisive, so a single occurrence
    # injected the whole rulebook.
    generated = {p + w for p in gate.PREFIXES for w in gate.PARTICIPLES
                 if gate.prefixed(p + w)}
    listed = set()
    readable = True
    for name in ("DECISIVE", "SUPPORTING"):
        words = listed_markers(source, name)
        if not check(f"{name} can still be read out of the source", words is not None):
            # continue, not return: the guard added an hour ago aborted the
            # address, window, cost, prompt and session-budget groups below,
            # which is the failure listed_markers() exists to stop. The sweep
            # itself is skipped, because a short `listed` makes every listed
            # marker look generated and turns one failure into a noisy second.
            readable = False
            continue
        listed |= set(words)
    generated |= (gate.DECISIVE | gate.SUPPORTING) - listed
    dictionaries = [Path(d) for d in ("/usr/share/dict/words", "/usr/share/dict/web2")
                    if Path(d).exists()]
    if dictionaries and readable:
        english = set()
        for path in dictionaries:
            english |= {w.strip().lower()
                        for w in path.read_text(errors="ignore").splitlines()}
        # And the one rule whose output is a predicate rather than a set.
        # suffixed() accepts anything matching -lech, so the only way to check
        # it is to run it over the dictionary rather than to intersect with it.
        collisions = sorted(generated & english)
        collisions += sorted(w for w in english if gate.suffixed(w))
        check(f"no generated marker is an English word ({len(generated)} generated)",
              not collisions, str(collisions))
    else:
        SKIPPED.append("generated markers vs an English dictionary: none installed")
        print("  skip  no generated marker is an English word  (no system dictionary)")

    # The apostrophe marks an elision and the elided spelling is what the lists
    # carry. "Wie geit's", the commonest greeting in the language, tokenised to
    # geit + s and matched nothing.
    check("an elision apostrophe joins the word",
          gate.is_dialect("Wie geit's?")[0] and gate.is_dialect("Hesch's gseh?")[0])

    # A generated marker is only safe if the PARTS are safe. German's
    # inseparable prefixes are where the one confirmed collision came from
    # (über + bracht = überbracht), and a participle stem that is itself German
    # is the other half of the same mistake: Bernese writes g-, German ge-.
    bad_prefix = sorted(set(gate.PREFIXES) & gate.GERMAN_INSEPARABLE)
    check("no separable prefix is one of German's inseparable ones",
          not bad_prefix, str(bad_prefix))
    german_shaped = sorted(p for p in gate.PARTICIPLES if p.startswith("ge"))
    check("no participle stem is written the German way",
          not german_shaped, str(german_shaped))

    # Every function that GENERATES markers must be inside the mutation scope,
    # or the most consequential code in the file is measured by nothing.
    mutation_scope = load(REPO / "scripts" / "mutation.py").DETECTION
    # The list here said ("velarised", "prefixed") and stayed green when
    # plural_ig was added to the hook and left out of DETECTION. A hand-written
    # list of what must be covered is one more thing to forget, so the hook now
    # names its own generators and this reads that tuple.
    generators = sorted(gate.GENERATORS)
    missing = [g for g in generators if g not in mutation_scope]
    check("every marker generator is inside the measured scope", not missing,
          f"{len(generators)} generators, missing {missing}")
    absent = [g for g in generators if not callable(getattr(gate, g, None))]
    check("and every one of them is a function in the hook", not absent,
          str(absent))
    # And the tuple has to be COMPLETE, or it is the same hand-written list one
    # file further along. Derived from the hook's syntax tree, and the first
    # version of this derivation was itself too narrow: it looked at `SET |=
    # f(SET)` and at is_marker, which are two of the THREE places the hook
    # already wires one. A predicate added inline to the `if any(...)` in
    # is_dialect, in the same style as the two that are there, invented a
    # marker for "Israeli" and pulled the full rulebook on an English sentence
    # with every gate in this repository green.
    #
    # So it fails CLOSED. Every module-level function reachable from a marker
    # set at import or from anywhere inside is_dialect must be classified,
    # either as a generator in the hook's own tuple or as a helper named right
    # here. A new function in that path is a failing check until someone says
    # which it is, rather than a silent hole.
    tree = ast.parse(HOOK.read_text(encoding="utf-8"))
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    marker_sets = {"DECISIVE", "SUPPORTING", "WEAK", "CASED"}

    def calls_in(node):
        return {c.func.id for c in ast.walk(node)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                and c.func.id in defined}

    derived = set()
    for node in tree.body:
        # `SET |= f(SET)` and `SET = SET | f(SET)` alike: the augmented form was
        # all the first version looked for, and the plain one slipped 120
        # invented decisive markers past both suites.
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in marker_sets for t in targets):
                derived |= calls_in(node.value)
        if isinstance(node, ast.FunctionDef) and node.name == "is_dialect":
            derived |= calls_in(node)
    # Functions in that path that decide nothing about markerhood. Naming them
    # here is the deliberate act the check exists to force.
    helpers = {"scan_window", "sentence_initial", "word_matches", "word_tokens",
               "strip_addresses", "looks_like_address",
               "strip_windows_paths", "looks_like_windows_path"}
    # Guard the guard: an empty derivation would satisfy any subset test.
    if check("the hook's syntax tree yields the marker-decision path",
             len(derived) >= 4, str(sorted(derived))):
        unclassified = sorted(derived - set(generators) - helpers)
        check("every function in that path is a generator or a named helper",
              not unclassified, f"unclassified: {unclassified}")
        check("and the hook's GENERATORS tuple names no more than are there",
              set(generators) <= derived,
              f"listed but not wired: {sorted(set(generators) - derived)}")

    # All three genders of the numeral, or the list carries a paradigm with a
    # hole in it: zwo and zwöi were markers and zwee was in neither tier.
    tiers = {w: (w in gate.DECISIVE or w in gate.SUPPORTING)
             for w in ("zwee", "zwo", "zwöi")}
    check("every gender of the numeral two is a marker", all(tiers.values()),
          str(tiers))

    check("the -lech adjective class is derived",
          gate.suffixed("möglech") and gate.suffixed("härzlechi")
          and not gate.suffixed("lech") and not gate.suffixed("blech"),
          "German spells it -lich, so the suffix decides on its own")
    # The second half used to be `is_dialect("Wo-n-i das gseh ha ...")`, which
    # contains the decisive marker gseh and therefore fired however the hyphen
    # rule behaved. Asserted on what strip_addresses actually leaves behind.
    check("an address is removed, a linking hyphen is not",
          not gate.is_dialect("The host itz-prod-01 is unreachable.")[0]
          and "Wo-n-i" in gate.strip_addresses("Wo-n-i das gseh ha bini erchlüpft."),
          "GLUE cannot do this: '.' would eat the marker before a full stop")

    # COST, asserted rather than hoped for. Three times now a change has made
    # the hook quadratic and shipped: 54 seconds of CPU on a 280 KB paste in
    # round 1, an outright hang on 60 KB without whitespace in round 23, and
    # 471 ms on 6000 hyphens in round 24. Every one was found by a reviewer
    # thinking to time it, because nothing here ever did. These shapes are the
    # ones that broke it, kept so the next author does not have to guess them.
    # looks_like_address and the window cut, checked directly rather than
    # through the corpus. The mutation score said 40% and 54% for these two,
    # the lowest in the file, and the reason is arithmetic: with 104 negative
    # rows a single false positive leaves precision at 99.2%, comfortably above
    # the 97% floor, so a broken address rule does not fail the gate. Precision
    # over a corpus is the wrong instrument for one function.
    print("hook: address detection")
    addresses = [
        # each of the three ways in, on its own, so "or" cannot become "and"
        ("scheme only", "https://example", True),
        ("at-sign only", "user@host", True),
        ("dot between word characters", "viu.com", True),
        ("hyphen then a digit", "itz-prod-01", True),
        # and the near misses that must NOT be blanked
        ("a hyphen with no digit", "Wo-n-i", False),
        ("a hyphen with no digit, longer", "Änis-Chräbeli", False),
        ("a digit before the hyphen only", "01-guet", False),
        ("a trailing full stop", "guet.", False),
        ("a leading full stop", ".guet", False),
        ("a lone full stop", ".", False),
        ("two full stops", "..", False),
        ("an empty chunk", "", False),
        ("one character", "a", False),
        ("a decimal number", "3.5", True),
        ("an ordinary word", "Bärndütsch", False),
        # The FIRST hyphen decides, not the last. `chunk.find("-")` ->
        # `chunk.rfind("-")` left all fifteen probes above green while
        # api-2-prod silently stopped being an address.
        ("a digit after the first hyphen only", "api-2-prod", True),
        # And the dot test needs a word character on BOTH sides. Turning its
        # `and` into an `or` was caught only by a metamorphic relation in
        # evaluate.py, which is the corpus instrument this block replaced.
        ("a dot before a closing quote", "guet.»", False),
        # The other side of the same rule, from the surviving-mutant list:
        # chunk[i - 1] -> chunk[i + 1] tests the right-hand character twice and
        # every probe above stayed green.
        ("a dot with punctuation before it", "a-.b", False),
        # And the hyphen has to BE there. `hyphen != -1` -> `hyphen >= -1` is
        # always true, chunk[0:] is then the whole chunk, and any word with a
        # digit anywhere in it became an address.
        ("digits but no hyphen at all", "abc123", False),
    ]
    for name, chunk, want in addresses:
        got = gate.looks_like_address(chunk)
        check(f"address: {name}", got == want, f"{chunk!r} -> {got}, wanted {want}")

    # Windows paths have a test of their own, because they have to leave
    # before the escape rule runs and the address rule runs after it. Both
    # prefixes on their own, and the near misses: every one of those is a
    # pasted string with escapes in it, where blanking the chunk would cost a
    # Bernese word.
    windows_paths = [
        ("a drive", "C:\\daten", True),
        ("a lower-case drive", "c:\\daten", True),
        ("a drive after a quote", '"D:\\daten\\tisch"', True),
        ("a drive with a backslash before the closing quote",
         '"D:\\daten\\"', True),
        ("a drive behind an option", "--out=D:\\daten", True),
        ("a drive after a label and an escaped quote",
         'cwd:\\"C:\\daten', True),
        # The SECOND colon decides here, so the search has to go on after a
        # colon that was only a label.
        ("a drive after a label and an escaped line break",
         'cwd:\\n"C:\\daten"', True),
        ("a share", "\\\\host\\share", True),
        ("a share after a quote", '"\\\\host\\share"', True),
        ("a share as JSON writes it", "\\\\\\\\host\\\\share", True),
        ("a share behind an option", "--out=\\\\host\\share", True),
        # A first name that starts like an escape is still a path as soon as
        # a second backslash follows it.
        ("a drive and a name that starts like an escape", "C:\\ritz\\menu", True),
        ("a drive and nothing behind it", "C:\\", True),
        ("a label before an escaped line break", "Note:\\nisch", False),
        # Two escapes, so that the second backslash is there and only the
        # letter not standing alone says it is a label.
        ("a label before two escapes and a further one", "Note:\\r\\nisch\\n",
         False),
        # One letter, a colon and an escaped line break: a label in a pasted
        # string, and the word behind it may be the only marker there is.
        ("a one-letter label before an escaped line break", '"Q:\\nIsch', False),
        ("a one-letter label before a Windows line end", '"Q:\\r\\nIsch', False),
        ("a one-letter label before an empty line", '"Q:\\n\\nIsch', False),
        ("a one-letter label before an escaped tab", "a:\\tisch", False),
        # No Windows name can hold a quote, so the backslash of an escaped one
        # is never a separator, wherever it stands.
        ("a one-letter label before an escaped quote", 'Q:\\"Isch', False),
        ("a one-letter label before a line break and a quote",
         'Q:\\n\\"Isch', False),
        ("a one-letter label, a line break, a word and a quote",
         'Q:\\nIsch\\"', False),
        ("an escaped object with one-letter keys",
         '{a:\\"isch\\",b:\\"foo\\"}', False),
        # The price of those, written down: one name directly under the drive
        # that starts with n, r or t is read as it was before.
        ("a drive and one name that starts like an escape", "C:\\temp", False),
        ("a colon with no letter before it", ":\\daten", False),
        ("a digit before the colon", "1:\\daten", False),
        ("a letter that is not ASCII before the colon", "ä:\\daten", False),
        ("a drive with a forward slash", "C:/daten/isch", False),
        ("an escaped line break", "error\\nID", False),
        ("two escaped line breaks", "Hallo\\nisch\\nguet", False),
        ("a doubled escape inside a string", "one\\\\nline", False),
        ("a doubled escape after a quote", '"\\\\nDas', False),
        # The pair must open the path, and a name must follow it at once. Both
        # of these are a string that was escaped twice, with a marker in it.
        ("two doubled escapes inside a string", "isch\\\\nguet\\\\nMerci", False),
        ("two doubled escapes behind a full stop",
         '"Danke.\\\\n\\\\nChasch', False),
        ("two doubled escapes behind a label", '"Frage:\\\\n\\\\nIsch', False),
        ("a doubled escape before a quote", '\\\\"isch\\\\"', False),
        ("a doubled escape before a bracket", '"\\\\(isch\\\\)"', False),
        ("two backslashes and nothing else", "\\\\", False),
        ("a relative path", "src\\tisch", False),
        ("an ordinary word", "Bärndütsch", False),
        ("an empty chunk", "", False),
    ]
    for name, chunk, want in windows_paths:
        got = gate.looks_like_windows_path(chunk)
        check(f"Windows path: {name}", got == want,
              f"{chunk!r} -> {got}, wanted {want}")
    # And what is left of the sentence around one: the path and nothing else
    # goes, and the whitespace stays, because the window is cut by counting
    # characters after this ran.
    around = "Chasch mer säge,  wo D:\\daten\\tisch\\plan\tisch?"
    check("a Windows path is removed and its sentence is not",
          gate.strip_windows_paths(around) == "Chasch mer säge,  wo \tisch?",
          repr(gate.strip_windows_paths(around)))
    # The same without a space between the two. What stands next to the path
    # can be the only marker in the prompt, or the full stop that lets the next
    # one count.
    next_to_a_path = [
        ("a full stop", "D:\\daten\\plan. Itz", ". Itz"),
        ("a bracket and a full stop", "(D:\\daten\\plan). Itz", "). Itz"),
        ("a dash", "D:\\daten\\plan- Itz", "- Itz"),
        ("a line number", "D:\\daten\\app.log:12:isch", ":12:isch"),
        ("nothing of an option in front of it", "--out=D:\\daten\\plan Itz",
         " Itz"),
        # Every sign a name is made of, or the rest of it is read as text.
        ("nothing, however the name is written",
         "D:\\daten\\a.b-c_d$e~f%g#h@i&j+k", ""),
        # In an escaped string the backslashes of the path are doubled, and a
        # single one is an escape. It comes back as the space it stands for.
        ("an escaped line end", '"C:\\\\daten\\nisch', '" isch'),
        ("the line end of a file from Windows", '"C:\\\\daten\\r\\nisch', '"  isch'),
        ("an escaped tab", '"C:\\\\daten\\tisch', '" isch'),
        ("an escaped line end behind a share",
         '"\\\\\\\\host\\\\daten\\nisch', '" isch'),
        ("an escaped line end behind a last backslash",
         '"C:\\\\daten\\\\\\nisch', '" isch'),
        ("an escaped line end in front of a path", "isch\\nC:\\\\daten", "isch "),
        ("an escaped line end in front of a share",
         "isch\\n\\\\\\\\host\\\\daten", "isch "),
        # Not in a path as somebody types it, where a name starts there.
        ("a name that starts like an escape", "D:\\daten\\nisch isch", " isch"),
        # What closed the thing around the path goes with it, or Itz would stand
        # in the middle of a sentence.
        ("a comma", "Pfad: D:\\daten\\plan, Itz", "Pfad:  Itz"),
        ("the end of an object", '{"p":"C:\\\\daten"}, Itz', '{"p":"" Itz'),
        ("the end of a table row", '"D:\\daten"| Itz', '"" Itz'),
        ("a backtick", "`D:\\daten`, Itz", " Itz"),
        # But only behind a path.
        ("a comma in a chunk of its own", 'uf D:\\daten "guet", Itz',
         'uf  "guet", Itz'),
    ]
    for name, text, want in next_to_a_path:
        got = gate.strip_windows_paths(text)
        check(f"next to a Windows path: {name}", got == want,
              f"{text!r} -> {got!r}, wanted {want!r}")
    # A path reaches across none of these, so that what stands in front of it
    # and between two of them is left as well.
    lost = []
    for sign in "\"'<|,;":
        fields = ["isch", "C:\\daten\\plan", "guet", "D:\\daten\\plan", "gsi"]
        want = sign.join(["isch", "", "guet", "", "gsi"])
        if gate.strip_windows_paths(sign.join(fields)) != want:
            lost.append(sign)
    check("next to a Windows path: the fields of a line without spaces",
          not lost, f"taken with the path beside {lost}" if lost else
          "between \" ' < | , and ;")

    # The three examples the README names, held to what the tokeniser really
    # does. The README described them as if the glued runs survived, because
    # the paragraph explains the problem and the rule in the same breath and
    # nothing checked which of the two it was describing.
    for chunk, want in (("api-gateway-7d4b9c8f5-itz9q", ["api", "gateway"]),
                        ("GET /api/het/modi", ["GET"]),
                        ("YWJj/itZ+Zm9v", [])):
        got = gate.word_tokens(chunk)
        check(f"the README's example survives as documented: {chunk}",
              got == want, f"{got} wanted {want}")

    # And that stripping actually removes them from the window while leaving
    # the sentence around them.
    stripped = gate.strip_addresses("Chasch das aaluege? viu.com isch kaputt.")
    check("an address is removed and its sentence is not",
          "viu.com" not in stripped and "Chasch" in stripped and "kaputt" in stripped,
          repr(stripped))

    print("hook: window boundaries")
    # The PRECUT threshold and the head/tail cut, at their exact edges. A
    # marker is planted so a wrong offset is visible rather than merely
    # plausible.
    filler = "lorem ipsum dolor sit amet "
    def pad(n):
        return (filler * (n // len(filler) + 2))[:n]
    # Absolute sizes, not gate.PRECUT * (SCAN_HEAD + SCAN_TAIL). Deriving the
    # fixture from the constant made both of these move with any change to it:
    # deleting the pre-cut entirely and setting PRECUT = 80 both left them
    # green, because the prompt was under the threshold by construction either
    # way. 200 KB is a real thing to paste into a prompt; the numbers below are
    # what the hook has to cope with, whatever the constants say this week.
    for size in (50_000, 200_000, 1_000_000):
        check(f"a marker at the very end of a {size:,}-character paste is seen",
              "isch" in gate.word_tokens(gate.scan_window(pad(size) + " isch")))
        check(f"a marker at the very start of a {size:,}-character paste is seen",
              "isch" in gate.word_tokens(gate.scan_window("isch " + pad(size))))
    # And the pre-cut must actually cut. Asserted on what NFC is HANDED, not on
    # the length of the window: the final return bounds the window to head plus
    # tail whatever the pre-cut did, so the earlier version of this check passed
    # with the pre-cut replaced by `return text` and was a duplicate of "the
    # window is bounded by head plus tail" two lines below. The whole point of
    # the pre-cut is that a megabyte never reaches NFC or strip_addresses.
    seen = []
    real_normalize = gate.unicodedata.normalize

    class Recorder:
        def normalize(self, form, text):
            seen.append(len(text))
            return real_normalize(form, text)

    gate.unicodedata = Recorder()
    try:
        gate.scan_window(pad(1_000_000))
    finally:
        gate.unicodedata = importlib.import_module("unicodedata")
    ceiling = gate.PRECUT * (gate.SCAN_HEAD + gate.SCAN_TAIL) + 1
    check("a 1 MB paste never reaches NFC whole",
          seen and max(seen) <= ceiling,
          f"largest slice normalised: {max(seen) if seen else 0:,} of 1,000,000, "
          f"ceiling {ceiling:,}")
    # The pre-cut is two-stage: a narrow slice for ordinary text, and a wide
    # one taken only when the narrow slice came back short because NFC SHRANK
    # it. Nine mutants survived on the line that chooses between them, because
    # nothing in the suite fed it text that shrinks. Decomposed Hangul is the
    # worst case at 3:1, and with the marker at raw offset 8001 the narrow
    # slice cannot reach it: forcing that branch makes this prompt silent.
    shrinking = ("\u1100\u1161\u11a8" * 2667 + " isch "
                 + "\u1100\u1161\u11a8" * 40000)
    check("a marker survives text that NFC shrinks 3:1",
          gate.is_dialect(shrinking)[0],
          f"{len(shrinking):,} raw chars, window "
          f"{len(gate.scan_window(shrinking)):,}")
    window = gate.scan_window(pad(200_000))
    check("the window is bounded by head plus tail",
          len(window) <= gate.SCAN_HEAD + gate.SCAN_TAIL + 1, f"{len(window)} chars")
    marked = pad(100_000) + " Das isch guet."
    check("a marker in the tail survives a large paste",
          gate.is_dialect(marked)[0])
    marked = "Das isch guet. " + pad(100_000)
    check("a marker in the head survives a large paste",
          gate.is_dialect(marked)[0])
    check("a marker only in the discarded middle does not",
          not gate.is_dialect(pad(100_000) + " Das isch guet. " + pad(100_000))[0])

    print("hook: cost")
    shapes = [
        ("6000 hyphens", "-" * 6000),
        ("alternating dot and dash", "-." * 3000),
        ("one 6000-character word", "a" * 6000),
        ("6000 escape sequences", "\\n" * 6000),
        ("2 MB of apostrophes", "a'b" * 700_000),
        # ESCAPED, not typed. A literal umlaut in this file is whichever of
        # the two forms an editor last wrote, and the precomposed one makes
        # NFC short-circuit: the shape called "umlaut" was measuring nothing
        # but a regex pass. Every non-ASCII fixture below is written as escapes
        # for the same reason, and assert_shapes checks they still do what
        # their names say.
        ("1 MB of a decomposed umlaut", "a\u0308" * 524_288),
        ("1 MB of combining marks", "a" + "\u0316" * 500_000 + "\u0334" * 500_000),
        ("2 MB of ordinary prose", "Please review the log. " * 91_000),
        # NFC-expanding codepoints: U+1D161 decomposes recursively into three
        # astral ones, two of them combining. This shape cost 70-79 ms when
        # the window normalised a slice eight times its own size.
        ("500k recursively-decomposing codepoints", "\U0001D161" * 500_000),
        # The only shape that reaches the WIDE pre-cut branch, which is taken
        # only when NFC shrinks the narrow slice more than 2:1. Without it,
        # PRECUT = 8 -> 40 was still invisible to every check here after the
        # per-shape budgets went in: nine times the text through NFC on the one
        # branch that does the most of it, and all nine shapes stayed green.
        ("1.2 MB of decomposed Hangul", "\u1100\u1161\u11a8" * 400_000),
        # The Windows path pass looks at every chunk once a drive or a share
        # prefix is anywhere in the text, so its worst case is many short
        # chunks behind one path. Just under the pre-cut, so all of them
        # reach it.
        ("4000 short words behind a Windows path", "C:\\a " + "ab " * 3990),
        # And the same pass inside one chunk, which it takes apart: a log line
        # without a space in it and with a path in every object.
        ("a 12 KB JSON line full of Windows paths",
         '{"p":"C:\\\\a\\\\b","t":"x"},' * 479),
    ]
    # Each shape is held to what it actually costs, not to one flat ceiling.
    # A single 50 ms budget over shapes ranging from 0.3 ms to 7 ms gave the
    # cheapest of them 170x of headroom, and at that distance the verdict had
    # started depending on what else was running: 31 ms idle against 57 ms with
    # eleven cosmic-ray workers busy. These are milliseconds measured on this
    # repository, re-scaled at run time by calibrate() so a slower or busier
    # machine does not fail on speed alone.
    #
    # What this DOES catch: the catastrophic class, which is the only one that
    # has ever shipped here. 54 seconds on a 280 KB paste, a hang on 60 KB,
    # 471 ms on 6000 hyphens; and replacing the pre-cut with `return text`
    # costs 280 ms on the recursively-decomposing shape against a 27 ms budget.
    #
    # What it does NOT catch, stated rather than implied: a constant-factor
    # regression of about 2x. Measured, PRECUT 8 -> 40 -> 200 on the Hangul
    # shape, which is the only one that reaches the wide branch at all:
    #
    #     PRECUT=8   1.77 ms      PRECUT=40   3.72 ms      PRECUT=200  13.33 ms
    #
    # 3x of headroom sees the last of those and not the middle one. Closing
    # that would mean a budget under 2x, which is inside the spread this
    # measurement has between an idle machine and a busy one, and a check that
    # fails once in twenty runs teaches people to re-run the suite. 3.7 ms on a
    # 1.2 MB paste is also not a defect a user could notice. So the line is
    # drawn here deliberately, and written down so nobody has to re-derive it.
    recorded = {
        "6000 hyphens": 0.29,
        "alternating dot and dash": 0.55,
        "one 6000-character word": 0.26,
        "6000 escape sequences": 0.34,
        "2 MB of apostrophes": 1.62,
        "1 MB of a decomposed umlaut": 1.36,
        "1 MB of combining marks": 0.28,
        "2 MB of ordinary prose": 1.89,
        "500k recursively-decomposing codepoints": 6.63,
        "1.2 MB of decomposed Hangul": 1.76,
        # Not from the same pass as the ten above: measured when each shape was
        # added, on another machine, and divided by what calibrate() said
        # there. Re-record them with the others the next time they are taken.
        "4000 short words behind a Windows path": 3.2,
        "a 12 KB JSON line full of Windows paths": 2.3,
    }
    # A shape with no recorded cost would silently fall back to the floor, so
    # the two lists are held to each other rather than zipped and hoped for.
    check("every cost shape has a recorded cost",
          sorted(recorded) == sorted(n for n, _ in shapes),
          str(set(recorded) ^ {n for n, _ in shapes}))
    # And a shape that names a Unicode property must have it. Both non-ASCII
    # shapes were typed rather than escaped and both were PRECOMPOSED: the
    # "umlaut" one short-circuited NFC entirely, and the one called "decomposed
    # Hangul" did not decompose, so the wide pre-cut branch it was added to
    # cover was still reached by nothing. A name is not a property.
    for name, blob in shapes:
        if "decompos" not in name and "Hangul" not in name:
            continue
        after = len(gate.unicodedata.normalize("NFC", blob))
        if "Hangul" in name:
            check(f"{name} really shrinks under NFC, which is what it is for",
                  after * 2 <= len(blob), f"{len(blob):,} -> {after:,}")
        else:
            check(f"{name} really costs NFC something",
                  after != len(blob), f"{len(blob):,} -> {after:,}")
    speed = calibrate()
    for name, blob in shapes:
        spent = fastest(lambda b=blob: gate.is_dialect(b))
        # 3x the recorded cost, never below 1.5 ms, which is where timing noise
        # stops being smaller than the measurement. The 50 ms line stays as the
        # promise made to a reader: a prompt hook runs before every message,
        # and a tenth of a second of it would be felt. It is scaled too, so a
        # slow runner fails on a regression and not on being a slow runner.
        budget = max(1.5, 3 * recorded.get(name, 0) * speed)
        check(f"is_dialect stays near its recorded cost: {name}",
              spent < budget and spent < 50 * speed,
              f"{spent:.2f} ms over {len(blob):,} chars, "
              f"recorded {recorded.get(name)} ms x{speed:.2f} "
              f"-> budget {budget:.2f} ms")

    # And the shape of the curve, not only its height. All three cost defects
    # in this history were superlinear: 54 s on a 280 KB paste, an outright
    # hang on 60 KB, 471 ms on 6000 hyphens. Everything past the window is
    # sliced away without being examined, so quadrupling the input must not
    # cost four times as much. A ratio needs no recorded number and does not
    # care how fast the machine is.
    for name, unit in (("hyphens", "-" * 100_000),
                       ("apostrophes", "a'b" * 200_000),
                       ("prose", "Please review the log. " * 30_000)):
        # INTERLEAVED, and the small side measured on both sides of the large
        # one. Timing them in two separate blocks let a sustained deschedule
        # land entirely on the large measurement, past all five of its rounds,
        # and this failed once in twenty-five iterations under contention:
        # small=2.00 large=6.15 on a relation whose true ratio is 1.03. A
        # measurement that reports a defect once in twenty-five runs teaches
        # people to re-run the suite, which is worse than not measuring.
        big = unit * 4
        small, large = float("inf"), float("inf")
        for _ in range(5):
            small = min(small, fastest(lambda u=unit: gate.is_dialect(u), rounds=1))
            large = min(large, fastest(lambda u=big: gate.is_dialect(u), rounds=1))
            small = min(small, fastest(lambda u=unit: gate.is_dialect(u), rounds=1))
        check(f"quadrupling the input does not quadruple the cost: {name}",
              large < max(2.0, 3 * small),
              f"{small:.2f} ms -> {large:.2f} ms, ratio {large / small:.2f}")

    # Every rule that GENERATES markers must have a negative case in the
    # labelled set. The dictionary sweep is English and every collision that
    # has reached main was German: überbracht, zäh, zwo, meinige, Geflechte,
    # grottenschlechte. No word list on this machine can see those, but the
    # corpus can, and this makes adding the rule and adding its counter-example
    # one action instead of two.
    corpus = (REPO / "corpus" / "labelled.tsv").read_text(encoding="utf-8")
    negatives = [ln.split("\t", 2)[2] for ln in corpus.splitlines()
                 if ln.startswith("xx\t") and ln.count("\t") >= 2]
    # The boundary, not the acceptance. A negative row that the rule ACCEPTS
    # would be a live false positive; what pins a guard is a row whose token
    # the rule's PATTERN matches and whose guard then rejects. That is the
    # German word sitting one character away from a Bernese one.
    near_miss = [t.lower() for line in negatives
                 for t in gate.TOKEN_RE.findall(line)
                 if gate.LECH_RE.match(t.lower())]
    # `str([]) or "advice"` never reaches the advice, because "[]" is truthy.
    # So the one case that needs the hint -- the corpus having no counter-example
    # left -- printed an empty list and no hint.
    check("the corpus holds a non-Bernese word the -lech guard must reject",
          bool(near_miss),
          str(sorted(set(near_miss))[:6]) if near_miss else
          "add one: a guard with no counter-example is a guard nobody checks")
    check("and the guard does reject every one of them",
          not any(gate.suffixed(t) for t in near_miss),
          str(sorted({t for t in near_miss if gate.suffixed(t)})))
    for rule, derived in (("velarised", gate.velarised(gate.DECISIVE | gate.SUPPORTING)),
                          ("plural_ig", gate.plural_ig(gate.DECISIVE | gate.SUPPORTING))):
        check(f"{rule}() produces something", bool(derived), "empty rule")

    print("hook: prompts that must load the rules")
    for i, (prompt, why) in enumerate(FIRES):
        ctx, err = run_hook(prompt, f"fire-{i}", tmp / f"fire{i}")
        check(f"fires: {why}", bool(ctx), err or f"{len(ctx or '')} chars")

    print("hook: prompts that must stay silent")
    for i, (prompt, why) in enumerate(SILENT):
        ctx, err = run_hook(prompt, f"silent-{i}", tmp / f"silent{i}")
        check(f"silent: {why}", ctx == "", err or f"injected {len(ctx or '')} chars")

    print("hook: session budget")
    cfg = tmp / "budget"
    first, err_a = run_hook("Chasch mer das erkläre?", "budget-1", cfg)
    second, err_b = run_hook("U chasch mer no säge werum?", "budget-1", cfg)
    # run_hook returns None when the hook exits non-zero, len(None) raises
    # TypeError, and the whole suite then stopped before the packaging,
    # citation and classifier checks ran: one crash hid every later result.
    # The stderr is carried into the detail rather than swallowed, so a hook
    # that will not start says why instead of reporting a mysterious 0 chars.
    if first is None or second is None:
        check("the hook runs at all for the session-budget checks", False,
              last_line(err_a, err_b))
    first, second = first or "", second or ""
    check("first decisive prompt gets the full rulebook", len(first) > 4000,
          f"{len(first)} chars")
    check("second gets the short checklist instead", 0 < len(second) < len(first),
          f"{len(second)} chars")
    # A supporting-only match must not spend the session's one full injection.
    # Asserted on absolute sizes, not on strong > weak: if the budget were
    # spent, the second prompt would return the CHECKLIST, which is still
    # longer than nothing, and a relative comparison can pass on both the
    # correct and the broken behaviour depending on which checklist is bigger.
    cfg2 = tmp / "budget2"
    weak, err_c = run_hook("Er het das nid gha.", "budget-2", cfg2)
    strong, err_d = run_hook("Chasch mer das erkläre?", "budget-2", cfg2)
    if weak is None or strong is None:
        check("the hook runs at all for the injection-budget checks", False,
              last_line(err_c, err_d))
    weak, strong = weak or "", strong or ""
    # Relative to the full injection for the same reason as in the lifetime
    # group: 2500 was a number to maintain, not a property.
    check("a supporting-only match gets the checklist",
          0 < len(weak) < len(strong) / 2, f"{len(weak)} chars")
    check("and does not consume the full injection", len(strong) > 4000,
          f"the following decisive prompt got {len(strong)} chars")

    print("hook: window")
    # The marker must STRADDLE a cut, and the filler around it must be ORDINARY
    # WORDS. Two earlier versions of this check proved nothing. The first put
    # the marker in the middle of the paste, where the window discards it
    # wholesale. The second used an unbroken run of letters as filler, so the
    # trim ate the entire window and returned a single character: the assertion
    # held with the trimming deleted, because there was nothing left to inspect
    # either way. Separated words leave a real window with a real fragment in it.
    filler = "lorem ipsum dolor sit amet "
    def pad(target):
        return (filler * (target // len(filler) + 2))[:target]
    # Two German words, because the two cuts leave opposite halves behind. A
    # head cut keeps a PREFIX, so "Verzeichnisch" cut there leaves "Verz" and
    # never "isch": the head probe held by construction and stayed green with
    # the head trim deleted, printing the invented token in its own detail
    # field. "Ischiasnerv" begins with the marker, so a wrong head trim leaves
    # exactly the fragment this is looking for.
    head_cut = pad(gate.SCAN_HEAD - 5) + " Ischiasnerv " + pad(4000)
    tail_cut = pad(4000) + " Verzeichnisch" + pad(gate.SCAN_TAIL - 9)
    for where, big in (("head", head_cut), ("tail", tail_cut)):
        window = gate.scan_window(big)
        tokens = gate.word_tokens(window.lower())
        # Guard the guard: an empty window would satisfy any "not in" assertion.
        if not check(f"the {where} window is non-empty", len(tokens) > 50,
                     f"{len(tokens)} tokens"):
            continue
        check(f"a token cut at the {where} boundary invents no marker",
              "isch" not in tokens,
              str([t for t in tokens if t not in filler.split()]))
    check("a short prompt passes through untouched",
          gate.scan_window("Chum mer luege") == "Chum mer luege")


def bdw_offline_checks():
    print("bdw: parsing")
    bdw = load(REPO / "scripts" / "bdw")

    # Entry 14099 writes a bare qualifier with a colon. The colon was not in the
    # stripped set, so the variant stayed glued to it and «Gspändleni» came back
    # as having no entry at all.
    heads = bdw.heads_of({"word": "Gspaane", "alt": "Schreibweisen: Gpsane, "
                          "Gspänli, Gschpändli, Oberland: Gspändleni",
                          "pos": "", "gloss": "", "url": ""})
    check("a colon-punctuated qualifier is stripped", "gspändleni" in heads,
          str(sorted(heads)))

    # Entry "äne, däne" continues in prose after a spaced dash, commas and all.
    ane = {"word": "äne, däne", "alt": "Schreibweisen: ääne - damit ändert nicht "
           "nur die Schreibung, auch die Aussprache! Im Raum Solothurn / "
           "Oberaargau und weiter östlich im Gebrauch.",
           "pos": "", "gloss": "", "url": ""}
    heads = bdw.heads_of(ane)
    check("the variant before a prose tail is found", "ääne" in heads)
    # Compared as an exact set, not by asking whether a few prose words are
    # absent: before the fix the prose survived as multi-word heads such as
    # "auch die aussprache! im raum solothurn", so a membership test on single
    # words passed while the parse was still wrong.
    check("the prose tail yields no headword at all",
          heads == {"äne, däne", "äne", "däne", "ääne"}, str(sorted(heads)))

    # An unspaced hyphen is part of the variant and must survive.
    heads = bdw.heads_of({"word": "Änischräbeli", "alt": "Schreibweisen: "
                          "Änis-Chräbeli", "pos": "", "gloss": "", "url": ""})
    check("a hyphenated variant is kept whole", "änis-chräbeli" in heads)

    # Entry 17410 carries a stray period between two variants, so the fragment
    # arrives as ". verworgle" and a whitespace-only strip leaves it unmatchable.
    heads = bdw.heads_of({"word": "verwörgge", "alt": "Schreibweisen: verworge, "
                          "verworgge,. verworgle", "pos": "", "gloss": "",
                          "url": ""})
    check("a stray mark at a fragment edge is removed", "verworgle" in heads,
          str(sorted(heads)))

    # Both directions of the head split, in one place, because fixing either
    # one alone has now broken the other twice.
    stolz = {"word": "stolz", "alt": "Schreibweisen: stouz, schtouz, etc.",
             "pos": "", "gloss": "", "url": ""}
    heads = bdw.heads_of(stolz)
    check("a bare abbreviation in a spelling list is not a headword",
          "etc" not in heads and "stouz" in heads, str(sorted(heads)))

    # A Schreibweisen field that holds PROSE must yield no variants at all.
    # Entry 13962 fills it with a German sentence about compound spelling, and
    # every clause of it became an EXACT headword: the query "Nomen werden
    # meist zusammen geschrieben" was certified as a Bernese word.
    prose = ("Schreibweisen: Nomen werden meist zusammen geschrieben "
             '("Huereseich"), doch trifft man auch die getrennte Schreibung '
             'an: "Das isch e huere Seich".')
    heads = bdw.heads_of({"word": "huere-", "alt": prose, "pos": "", "gloss": "",
                          "url": ""})
    check("a prose Schreibweisen field yields no spelling variant",
          not any(len(h.split()) > 4 for h in heads), str(sorted(heads)))

    # A two-token region label. The qualifier loop strips one known word at a
    # time, so "Stadt Bern: neime" never produced the bare word and bdw called
    # a listed variant nonexistent.
    heads = bdw.heads_of({"word": "nöime", "alt": "Schreibweisen: Stadt Bern: "
                          "neime, neimedüre", "pos": "", "gloss": "", "url": ""})
    check("a multi-token region label is stripped", "neime" in heads,
          str(sorted(heads)))

    # A grammatical label in front of a variant. plausible() rejected the whole
    # fragment because a lower-case word follows the full stop, so the variant
    # never reached the qualifier loop that exists to strip that very label.
    heads = bdw.heads_of({"word": "abhälfe", "alt": "Schreibweisen: abhäufe, "
                          "PP. abghoufe", "pos": "", "gloss": "", "url": ""})
    check("a variant behind a grammatical label survives", "abghoufe" in heads,
          str(sorted(heads)))

    # Sentence punctuation at the END of a fragment. tidy() stripped it off the
    # edges before plausible() looked for it, so the veto could never fire in
    # the position sentence punctuation actually occupies.
    tag = {"word": "Tag", "pos": "m., Pl. Tage, Dim. Tägli n.",
           "alt": 'Schreibweisen: Taag, das allgemein schweizerische "Tääg" '
                  'hört man oft, wir empfehlen es nicht!',
           "gloss": "", "url": ""}
    heads = bdw.heads_of(tag)
    check("a clause ending in sentence punctuation is not a headword",
          "wir empfehlen es nicht" not in heads and "taag" in heads,
          str(sorted(heads)))
    # And the same entry proves the pos bracket is harvested: Tägli is listed
    # only there, never in the Schreibweisen line.
    check("forms listed in the grammar bracket are heads", "tägli" in heads,
          str(sorted(heads)))

    # An unbracketed note continuation, with no dash to cut at.
    heads = bdw.heads_of({"word": "Brosme", "pos": "m., Pl. unverändert, "
                          "Dim. Brösmeli, Bröseli, Brösi n.",
                          "alt": "Schreibweisen: Broosme, Bröösmeli Aussprache: "
                                 "langes o/ö in Broosme/Bröösmeli/Brööseli, "
                                 "kurzes ö in Bröseli/Brösi",
                          "gloss": "", "url": ""})
    check("a named note label is cut like a dash", "langes o" not in heads,
          str(sorted(h for h in heads if " " in h)))
    check("both diminutives of the same entry are heads",
          {"bröseli", "brösi"} <= heads, str(sorted(heads)))
    check("a grammar placeholder is not a head", "unverändert" not in heads)

    # The grammar bracket. Reading it recovers the inflected forms the site
    # lists nowhere else, and it brought the LABELS with it: Adj., Adv., m., f.
    # and n. became heads of their own, so `bdw adj` answered EXACT for ten
    # unrelated entries. Twenty-three of fifty-six real entries did it.
    heads = bdw.heads_of({"word": "suber", "pos": "Adj./Adv.", "alt": "",
                          "gloss": "", "url": ""})
    check("a bare grammar label is not a headword", heads == {"suber"},
          str(sorted(heads)))
    heads = bdw.heads_of({"word": "Brosme", "alt": "",
                          "pos": "m., Pl. unverändert, Dim. Brösmeli, Bröseli, "
                                 "Brösi n.", "gloss": "", "url": ""})
    check("the forms in the bracket are still harvested",
          {"brösmeli", "bröseli", "brösi"} <= heads, str(sorted(heads)))
    check("and no fragment carries a label with it",
          not any("." in h or h.split()[-1] in bdw.QUALIFIERS for h in heads),
          str(sorted(h for h in heads if " " in h or "." in h)))

    # The QUERY goes through the same cleaning as the heads. It did not, so a
    # word typed or pasted with punctuation on it could never equal any head,
    # and the answer was the flat "no entry" this tool must not give.
    for raw, want in (("«suber»", "suber"), ("gäng,", "gäng"),
                      ('"öppis"', "öppis"), ("verworgle.", "verworgle")):
        check(f"the query {raw} is cleaned to {want}", bdw.tidy(raw) == want,
              repr(bdw.tidy(raw)))

    # The headword itself is never filtered, whatever it looks like. Filtering
    # it made bdw answer "this word does not exist" for öppis and öpper.
    for word in ("öppis", "öpper", "sech"):
        heads = bdw.heads_of({"word": word, "alt": "", "pos": "", "gloss": "",
                              "url": ""})
        check(f"the headword «{word}» is its own match", word in heads)

    # But a bare reflexive split off a composite headword is not a form of it.
    heads = bdw.heads_of({"word": "gfreue, sech", "alt": "", "pos": "",
                          "gloss": "", "url": ""})
    check("a split-off bare «sech» is not a headword", "sech" not in heads,
          str(sorted(heads)))

    # A multi-word idiom must not register its last word as a headword.
    heads = bdw.heads_of({"word": "es git ke Zwyfu", "alt": "", "pos": "",
                          "gloss": "", "url": ""})
    check("the last word of an idiom is not a headword", "zwyfu" not in heads,
          str(sorted(heads)))


def notice_online_checks():
    """NOTICE quotes pdf-overlap. Check that the quote is still the output.

    Needs the PDF and pdftotext, so it lives with the network checks. Every
    headline line the script prints for each of the three files must appear in
    NOTICE verbatim. Four rounds running, a hand-maintained sentence in NOTICE
    disagreed with the block printed directly above it.
    """
    print("NOTICE: quoted measurements are current")
    notice = (REPO / "NOTICE").read_text(encoding="utf-8")
    targets = [[], ["--file", "rules/schrybwys-compact.md"],
               ["--file", "hooks/berndeutsch_gate.py"]]
    for target in targets:
        proc = subprocess.run([sys.executable, str(REPO / "scripts" / "pdf-overlap")]
                              + target, capture_output=True, text=True,
                              cwd=str(REPO), timeout=300)
        label = " ".join(target) or "the rulebook"
        if proc.returncode != 0:
            # pdf-overlap needs the network and pdftotext. Neither is a property
            # of this repository, and exit 3 is the script itself refusing to
            # guess without poppler. Whether NOTICE is current is then genuinely
            # unknown, and unknown is reported as skipped, not as failed. The
            # extraction logic that actually broke is covered offline in
            # overlap_checks().
            # Through last_line(), which is where this same shape was fixed
            # twice already: a stderr holding nothing but whitespace is truthy,
            # its splitlines() is empty, and [-1] then aborted the --online run.
            why = last_line(proc.stderr, f"exit {proc.returncode}")
            SKIPPED.append(f"NOTICE vs pdf-overlap for {label}: {why}")
            print(f"  skip  NOTICE vs {label}  {why}")
            continue
        headline = [ln.strip() for ln in proc.stdout.splitlines()
                    if ln.startswith(("illustrative words", "also occurring",
                                      "shared ", "no shared", "sequences that are",
                                      "every shared sequence"))]
        # A subset test passes trivially on an empty subset. If the prefixes
        # ever stop matching the script's output, this check would go green on
        # a NOTICE quoting nothing at all, which is the failure it exists to
        # catch. Every target prints at least the two count lines plus a verdict.
        if not check(f"pdf-overlap output for {label} was read",
                     len(headline) >= 3, f"{len(headline)} headline lines"):
            continue
        missing = [ln for ln in headline if ln not in notice]
        check(f"NOTICE quotes {label} correctly", not missing,
              "; ".join(missing[:2]))


def bdw_online_checks():
    print("bdw: against berndeutsch.ch")
    cases = [
        ("öppis", 0), ("öpper", 0), ("gäng", 0),      # real headwords
        ("ääne", 0), ("Gspändleni", 0),               # variants that once failed
        ("Änis-Chräbeli", 0),                         # hyphen kept whole
        ("xyzzyfoobar", 1),                           # genuinely absent
    ]
    for word, expected in cases:
        proc = subprocess.run([sys.executable, str(REPO / "scripts" / "bdw"),
                               "-q", word], capture_output=True, text=True,
                              timeout=180)
        if proc.returncode == 2:
            # Exit 2 is bdw correctly saying "unknown", which is what it emits
            # when the network is down or the page cap truncated the walk. It is
            # not a repository failure, and recording it as one made an offline
            # machine look like a broken repository, which is exactly what the
            # module docstring promises will not happen. Counted and reported,
            # not failed.
            SKIPPED.append(f"«{word}»: lookup unknown, not disproven")
            print(f"  skip  «{word}»  lookup unknown (transport or page cap)")
            continue
        check(f"«{word}» exits {expected}", proc.returncode == expected,
              f"got {proc.returncode}")


def corpus_checks():
    print("bd-corpus: scoring")
    corpus = load(REPO / "scripts" / "bd-corpus")
    for name in ("L_VOC", "BERN", "OTHER"):
        pattern = getattr(corpus, name)
        alts = pattern.pattern.split("(", 1)[1].rsplit(")", 1)[0].split("|")
        # On the SOURCE alternation, not through the compiled pattern. The
        # patterns carry re.IGNORECASE, so searching them for a capitalised
        # alternative always succeeds and the check could no longer see the
        # regression it exists for: score() lowercases its input, and a marker
        # written Wäut stopped counting while still looking present.
        upper = sorted(a for a in alts if a != a.lower())
        check(f"every {name} alternative is written lower case", not upper,
              str(upper))
        dead = [a for a in alts if not pattern.search(a.lower())]
        check(f"every {name} marker can match lowercased text", not dead, str(dead))
    # Article-sized fixtures, not one-liners. score() normalises to markers per
    # 1000 characters, so a 48-character snippet is amplified about twentyfold
    # and lands at 333 against a threshold of 1.0. At that distance the marker
    # WEIGHTS are untested: changing them from 4 and -6 to 1 and -1 left the
    # suite green. A realistic paragraph puts the result in the range the
    # threshold actually discriminates in.
    padding = ("Die Sitzig het am Nomittag im ne chlyne Saal aagfange u het "
               "meh weder zwo Stund duuret, wil no viu z bespräche gsy isch. ")
    neutral = ("Der Text beschreibt ein Verfahren, das in mehreren Schritten "
               "abläuft und dabei verschiedene Aspekte gleichzeitig behandelt. ")
    bernese = ("Es isch aut u viu Gäud gsy, si hei nid gwüsst was mache. "
               + padding * 6)
    other = ("Es isch bikannt gsii, si hän nöd gwüsst, mit viel Ziit. "
             + neutral * 6)
    for label, text, ok in (
            ("Bernese text scores above the keep threshold", bernese,
             lambda s: s > corpus.KEEP_THRESHOLD),
            ("another Alemannic variant scores below zero", other,
             lambda s: s < 0)):
        score = corpus.score(text)
        check(label, ok(score), f"{score:.2f} over {len(text)} chars")
    # And the two must be far enough apart that the threshold is doing work
    # rather than sitting in the noise.
    check("the two are separated by more than the threshold",
          corpus.score(bernese) - corpus.score(other) > corpus.KEEP_THRESHOLD,
          f"{corpus.score(bernese) - corpus.score(other):.2f} apart")

    # The WEIGHTS themselves. The paragraphs above land about 47x above the
    # threshold, so changing 4 and -6 to 1 and -1 left every check up to here
    # green: the comment eight lines up claimed the article-sized fixture had
    # fixed that and it had not. A ratio between three texts of the SAME length
    # measures the weights and nothing else, and does not care how far from the
    # threshold any of them sits.
    pad = "und dann noch etwas Text zum Auffuellen der Zeile hier. " * 8
    only_bern = ("isch nid het hei " + pad)[:300]
    only_voc = ("viu wöu gäud schnäu " + pad)[:300]
    only_other = ("nöd gsii deet hän " + pad)[:300]
    # Same length and the same number of markers, or the ratio measures the
    # fixture. The first version of this got the padding wrong, all three came
    # out at a different length, and 4.0 arrived as 3.95.
    counts = (len(corpus.BERN.findall(only_bern)),
              len(corpus.L_VOC.findall(only_voc)),
              len(corpus.OTHER.findall(only_other)))
    if check("the three weight fixtures are comparable",
             len({len(only_bern), len(only_voc), len(only_other)}) == 1
             and len(set(counts)) == 1 and counts[0] == 4,
             f"lengths {len(only_bern)}/{len(only_voc)}/{len(only_other)}, "
             f"markers {counts}"):
        b, v, o = (corpus.score(t) for t in (only_bern, only_voc, only_other))
        check("a Lötschberg-vocabulary marker counts four times a common one",
              abs(v - 4 * b) < 0.01, f"{v:.2f} against 4 x {b:.2f}")
        check("a foreign-variant marker counts minus six",
              abs(o + 6 * b) < 0.01, f"{o:.2f} against -6 x {b:.2f}")


def packaging_checks():
    """Check the manifest that `claude plugin validate` does not look at.

    At the repo root the marketplace manifest shadows the plugin: validate
    reports only "Validating marketplace manifest" and exits 0 with
    hooks/hooks.json corrupted four different ways. That file is the entire
    wiring for a plugin install, so nothing was checking the thing most likely
    to break silently.
    """
    print("packaging: hooks.json")
    try:
        wiring = json.loads((REPO / "hooks" / "hooks.json").read_text())
    except Exception as exc:
        check("hooks.json parses", False, f"{type(exc).__name__}: {exc}")
        return
    check("hooks.json parses", True)
    entries = wiring.get("hooks", {}).get("UserPromptSubmit")
    if not check("it registers a UserPromptSubmit hook", bool(entries),
                 str(sorted(wiring.get("hooks", {})))):
        return
    commands = [h for entry in entries for h in entry.get("hooks", [])]
    check("exactly one command is registered", len(commands) == 1,
          str(len(commands)))
    for command in commands:
        check("the command is the exec form with args",
              command.get("type") == "command" and isinstance(command.get("args"), list),
              str(command))
        args = command.get("args") or []
        target = args[0] if args else ""
        check("its script path uses ${CLAUDE_PLUGIN_ROOT}",
              "${CLAUDE_PLUGIN_ROOT}" in target, target)
        resolved = REPO / target.replace("${CLAUDE_PLUGIN_ROOT}/", "")
        check("its script path resolves inside the repo", resolved.is_file(),
              str(resolved))
        check("the script is executable", os.access(resolved, os.X_OK), str(resolved))

    # Nothing outside the known top-level names. Two artefacts of the relative
    # CLAUDE_CONFIG_DIR bug were committed before it was fixed: relcfg/ and a
    # directory whose name is a single space.
    listing = subprocess.run(["git", "ls-files"], cwd=str(REPO),
                             capture_output=True, text=True)
    tracked = [p for p in listing.stdout.split("\n") if p.strip()]
    if listing.returncode != 0 or not tracked:
        # Without this, an absent git leaves stdout empty, tracked is [""] and
        # the check reports ok having verified nothing at all.
        SKIPPED.append("tracked-path check: git ls-files gave nothing")
        print("  skip  no tracked path outside the known set  (git unavailable)")
    else:
        allowed = {"hooks", "scripts", "rules", "corpus", ".claude-plugin",
                   ".github", "README.md", "NOTICE", "LICENSE", ".gitignore",
                   # Linter configuration, read by the workflow that lints the
                   # workflows. Both belong at the root: that is where yamllint
                   # and markdownlint-cli2 look, and neither takes a path to one.
                   ".yamllint", ".markdownlint-cli2.jsonc",
                   # Renovate is switched off here in favour of Dependabot, and
                   # the only place Renovate reads that from is the root.
                   "renovate.json"}
        stray = sorted({p.split("/")[0] for p in tracked} - allowed)
        check("no tracked top-level name outside the known set", not stray,
              str(stray))
        # And every segment, not only the first. The guard inspected
        # path.split("/")[0], so scripts/relcfg/... and hooks/ /... would both
        # have passed: the two artefacts it was written for, moved one level
        # down. A blank or whitespace segment is never intentional.
        buried = sorted(p for p in tracked
                        for seg in p.split("/")
                        if not seg.strip() or seg == "relcfg")
        check("no tracked path has a blank or stray segment", not buried,
              str(buried))

    # Guarded the way hooks.json is, twenty lines up. Unguarded, a malformed
    # manifest raised out of this function and the run stopped before the
    # overlap, citation, installer, config-dir, mutation-order, README-number
    # and classifier groups ran. A corrupt manifest is the exact defect this
    # function exists to catch, so it has to be one failed check.
    try:
        plugin = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text())
        market = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text())
    except Exception as exc:
        check("both plugin manifests parse", False, f"{type(exc).__name__}: {exc}")
        return
    check("both plugin manifests parse", True)
    names = [p.get("name") for p in market.get("plugins", [])]
    check("the marketplace lists the plugin by its own name",
          plugin.get("name") in names, f"{plugin.get('name')} vs {names}")
    versions = [p.get("version") for p in market.get("plugins", [])
                if p.get("name") == plugin.get("name")]
    check("both manifests agree on the version",
          versions == [plugin.get("version")],
          f"{plugin.get('version')} vs {versions}")


def overlap_checks():
    """Check that pdf-overlap still measures the text it claims to measure.

    Round 13 had it counting 943 words of Python source instead of the 101-word
    CHECKLIST embedded in it, and reporting a comfortable percentage for the
    wrong text. No network and no pdftotext needed: the extraction is the part
    that broke, so that is the part checked.
    """
    print("pdf-overlap: what it measures")
    overlap = load(REPO / "scripts" / "pdf-overlap")
    hook_source = HOOK.read_text(encoding="utf-8")
    text, embedded = overlap.rules_text(HOOK, hook_source)
    check("a .py target measures its embedded constant, not the source",
          embedded == "CHECKLIST" and len(text) < len(hook_source) / 4,
          f"{embedded}, {len(text)} of {len(hook_source)} chars")
    check("the embedded text is the checklist itself",
          "Quick checklist" in text and "def " not in text)
    book = REPO / "rules" / "schrybwys.md"
    text, embedded = overlap.rules_text(book, book.read_text(encoding="utf-8"))
    # Both halves. `embedded is None` alone was satisfied by returning "" for
    # every non-.py file, which would have measured the overlap of an empty
    # rulebook against the PDF and reported a reassuring 0%.
    check("a markdown target is measured whole",
          embedded is None and text == book.read_text(encoding="utf-8"),
          f"{embedded}, {len(text)} chars")
    overlap_cache_checks(overlap)


def overlap_cache_checks(overlap):
    """Where pdf-overlap keeps the PDF.

    It was a fixed name in the system temp directory, which any other user of
    the machine can create first and fill. The environment is set here rather
    than read, so the checks say the same on every machine, and main() is run
    for real: only pdf_text() is replaced, the one step that needs the network
    and pdftotext, by a stand-in that notes the directory it was handed.
    """
    print("pdf-overlap: where it keeps the PDF")
    used = []
    overlap.pdf_text = lambda cache: used.append(Path(cache)) or ""

    def run(*args, home, xdg=None):
        """main() in that environment: the directory it used, or None when it
        could not make one, and what it said on stderr."""
        saved = {k: os.environ.get(k) for k in ("HOME", "XDG_CACHE_HOME")}
        argv, notes = sys.argv, io.StringIO()
        try:
            os.environ["HOME"] = str(home)
            os.environ.pop("XDG_CACHE_HOME", None)
            if xdg is not None:
                os.environ["XDG_CACHE_HOME"] = str(xdg)
            sys.argv = ["pdf-overlap", *args]
            with (contextlib.redirect_stdout(io.StringIO()),
                  contextlib.redirect_stderr(notes)):
                overlap.main()
        except OSError as exc:
            return None, f"{type(exc).__name__}: {exc}"
        finally:
            sys.argv = argv
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return used.pop(), notes.getvalue().strip()

    def private(cache):
        return (cache is not None and cache.is_dir()
                and cache.stat().st_mode & 0o777 == 0o700)

    with tempfile.TemporaryDirectory(prefix="bd-cache-") as tmp:
        home, xdg, named = (Path(tmp) / n for n in ("home", "xdg", "named"))
        cache, notes = run(home=home)
        check("the PDF is kept in the user's own cache directory",
              cache == home / ".cache" / "berndeutsch-for-ai" and private(cache)
              and "--cache" not in notes, f"{cache}  {notes}")
        cache, notes = run(home=home, xdg=xdg)
        check("and in XDG_CACHE_HOME where that is set",
              cache == xdg / "berndeutsch-for-ai" and private(cache),
              f"{cache}  {notes}")
        cache, notes = run(home=home, xdg="relative/cache")
        check("but not in a relative XDG_CACHE_HOME",
              cache == home / ".cache" / "berndeutsch-for-ai", f"{cache}  {notes}")
        cache, notes = run("--cache", str(named), home=home, xdg=xdg)
        check("--cache decides over both",
              cache == named and named.is_dir(), f"{cache}  {notes}")

        # An account without a home. The usual one has a home in name that is
        # not there and cannot be made: /nonexistent, or / in a container. A
        # file in its place refuses in the same way, and refuses root too. The
        # other kind has nothing that is a path at all. Both get a directory
        # nobody can have made first, and are told how to keep the PDF.
        blocked = Path(tmp) / "file"
        blocked.write_text("", encoding="utf-8")
        fresh = []
        for what, where in (("a home that cannot be written to", blocked),
                            ("a HOME that is no path", "no-home-here")):
            cache, notes = run(home=where)
            check(f"with {what} it is a fresh directory of its own",
                  private(cache) and not any(cache.iterdir())
                  and "--cache" in notes, f"{cache}  {notes}")
            fresh.append(cache)
        check("and never the same one twice", len(set(fresh)) == 2,
              " ".join(map(str, fresh)))
        for cache in fresh:
            if cache is not None and cache.name.startswith("bd-pdf-"):
                cache.rmdir()
        # Asked for by name, it is that directory or none: going elsewhere
        # would measure a PDF nobody meant.
        cache, notes = run("--cache", str(blocked / "x"), home=home)
        check("a --cache that cannot be made is refused", cache is None,
              f"{cache}  {notes}")


def mutation_order_checks():
    """The measured source must be read AFTER the tree is staged.

    Read before, and a live run attributes its mutants using the PREVIOUS
    run's copy: every line number still resolves to some function, so the
    report looks entirely normal and is wrong by however many lines the file
    has moved. That shipped, and the wrong numbers were quoted to a user
    before anything noticed. Checked as source ORDER because that is exactly
    what the invariant is.
    """
    print("mutation.py: reads the source it measured")
    tree = ast.parse((REPO / "scripts" / "mutation.py").read_text(encoding="utf-8"))
    main = next((n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == "main"), None)
    if not check("mutation.py has a main()", main is not None):
        return
    stage_line = source_line = None
    for node in ast.walk(main):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "stage":
            stage_line = node.lineno
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", "") == "source"):
            source_line = node.lineno
    if not check("it stages and it reads a source", stage_line and source_line,
                 f"stage at {stage_line}, source at {source_line}"):
        return
    check("the source is read after staging", source_line > stage_line,
          f"stage() on line {stage_line}, source read on line {source_line}")

    # Mutants inside a nested closure belong to the function that contains it.
    # Attributed to the closure's own name they fall outside DETECTION and are
    # dropped from the score, so refactoring a branch into a helper RAISES the
    # number by deleting the mutants it was failing.
    mutation = load(REPO / "scripts" / "mutation.py")
    # Against the real hook, not a toy. A two-line sample produces one span, so
    # owner() went untested; and with ast.walk recording nested defs the
    # sort-then-first-match still returned "outer", so collect() went untested
    # too. Either half could be broken alone and this check stayed green. The
    # hook has a genuine nested closure, counts() inside is_dialect, which is
    # the exact case that once removed 18 mutants from the score.
    gate_source = HOOK.read_text(encoding="utf-8")
    owner = mutation.owner_map(gate_source)
    inside = [n.lineno for n in ast.walk(ast.parse(gate_source))
              if isinstance(n, ast.FunctionDef) and n.name == "counts"]
    if check("the hook still has the nested closure this pins", bool(inside)):
        check("a nested closure is attributed to its enclosing function",
              owner(inside[0] + 1) == "is_dialect",
              f"line {inside[0] + 1} -> {owner(inside[0] + 1)}")
    total = len(gate_source.splitlines())
    check("the closure is never an owner in its own right",
          "counts" not in {owner(n) for n in range(1, total + 1)})

    # Every name the score filters on must still exist in the hook. Renaming
    # word_matches raised the reported figure from 83.1% to 84.4% by removing
    # the 25 mutants that function was doing worst on.
    gate_src = HOOK.read_text(encoding="utf-8")
    defined = {n.name for n in ast.parse(gate_src).body
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    absent = sorted(set(mutation.DETECTION) - defined)
    check("every DETECTION name still exists in the hook", not absent, str(absent))


def config_dir_checks():
    """An unresolvable ~user must yield nowhere, not a directory called "~user".

    expand() falls back to the literal string so the hook survives, but
    mkdir(parents=True) on a name starting with a tilde does not fail: it
    creates that directory wherever the hook was started, which for a prompt
    hook is the user's project, on every prompt.
    """
    print("hook: config directory")
    gate = load(HOOK)
    saved = os.environ.get("CLAUDE_CONFIG_DIR")
    try:
        os.environ["CLAUDE_CONFIG_DIR"] = "~nosuchuser-" + "x" * 12 + "/.claude"
        got = gate.config_dir()
        check("an unresolvable ~user gives no config directory", got is None,
              str(got))
        # A RELATIVE value did the same damage without a tilde: the hook built
        # its state tree in whatever directory it was started in, which for a
        # prompt hook is the user's project. It happened: a review agent's
        # probe left relcfg/cache/berndeutsch-gate/env-test in this repository
        # and it was committed.
        for bad in ("relcfg", "./x/y", " ", "cache"):
            os.environ["CLAUDE_CONFIG_DIR"] = bad
            check(f"a relative config dir gives nowhere: {bad!r}",
                  gate.config_dir() is None, str(gate.config_dir()))
        os.environ["CLAUDE_CONFIG_DIR"] = "/tmp/bd-cfg-check"
        check("an ordinary path still resolves",
              gate.config_dir() == Path("/tmp/bd-cfg-check"))
    finally:
        if saved is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = saved

    # The OTHER way in. With CLAUDE_CONFIG_DIR unset the directory is derived
    # from HOME, and that path had no test at all: three mutants survived on
    # its `return None`. A relative HOME is the same defect as a relative
    # CLAUDE_CONFIG_DIR, which is the one that littered this repository.
    saved_cfg, saved_home = (os.environ.get("CLAUDE_CONFIG_DIR"),
                             os.environ.get("HOME"))
    try:
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        for bad in ("relhome", "~nosuchuser-xxxxxxxxxxxx", "."):
            os.environ["HOME"] = bad
            check(f"a HOME that is not an absolute path gives nowhere: {bad!r}",
                  gate.config_dir() is None, str(gate.config_dir()))
        os.environ["HOME"] = "/tmp/bd-home-check"
        check("and an ordinary HOME gives its .claude",
              gate.config_dir() == Path("/tmp/bd-home-check/.claude"),
              str(gate.config_dir()))
    finally:
        for key, value in (("CLAUDE_CONFIG_DIR", saved_cfg), ("HOME", saved_home)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # sweep() deletes session markers older than a fortnight. Untested: three
    # mutants survived in it, including one that deleted nothing and one that
    # deleted everything. A hook that never sweeps grows a file per session
    # forever; a hook that sweeps everything spends the full rulebook again on
    # every prompt of the session it is in the middle of.
    with tempfile.TemporaryDirectory(prefix="bd-sweep-") as tmp:
        state = Path(tmp)
        old, fresh = state / "old-session", state / "fresh-session"
        old.write_text("x")
        fresh.write_text("x")
        long_ago = time.time() - 30 * 86400
        os.utime(old, (long_ago, long_ago))
        # And the threshold itself, one day either side of it. Without these a
        # fortnight could become an hour or a year and nothing would notice:
        # the pair above is 30 days against 0 and holds for any cutoff between.
        just_under, just_over = state / "day-13", state / "day-15"
        just_under.write_text("x")
        just_over.write_text("x")
        for path, age in ((just_under, 13), (just_over, 15)):
            when = time.time() - age * 86400
            os.utime(path, (when, when))
        gate.sweep(state)
        check("sweep removes a marker older than a fortnight", not old.exists())
        check("and keeps one from this session", fresh.exists())
        check("a marker 13 days old is kept", just_under.exists())
        check("a marker 15 days old is not", not just_over.exists())
        # And it must not raise on a directory that is not there, since it runs
        # on every prompt and the state tree may never have been created.
        try:
            gate.sweep(state / "nosuchdir")
            check("sweeping a missing directory is not an error", True)
        except OSError as exc:
            check("sweeping a missing directory is not an error", False, str(exc))

    # A rulebook that exists and cannot be read. build_context catches the
    # OSError in two places, and neither was exercised: what must NOT happen is
    # an injection that names a rulebook, contains no rules, and marks the
    # session served, leaving the user with neither the rules nor the checklist
    # for the rest of it.
    with tempfile.TemporaryDirectory(prefix="bd-unreadable-") as tmp:
        book = Path(tmp) / "schrybwys.md"
        book.write_text("y y y\n" * 200, encoding="utf-8")
        os.chmod(book, 0)
        readable = True
        try:
            book.read_text(encoding="utf-8")
        except OSError:
            readable = False
        if readable:
            # Running as root, or on a filesystem that ignores the mode. The
            # branch is then genuinely untestable here rather than passing.
            SKIPPED.append("unreadable rulebook: this user can read mode 000")
            print("  skip  an unreadable rulebook  this user can read mode 000")
        else:
            saved_rules = os.environ.get("BERNDEUTSCH_RULES")
            try:
                os.environ["BERNDEUTSCH_RULES"] = str(book)
                text, emitted = gate.build_context(HOOK.parent, True, None)
                check("an unreadable rulebook does not mark the session served",
                      not emitted, f"emitted={emitted}")
                check("and the user gets the checklist instead of nothing",
                      "closed i -> y" in text, f"{len(text)} chars")
            finally:
                if saved_rules is None:
                    os.environ.pop("BERNDEUTSCH_RULES", None)
                else:
                    os.environ["BERNDEUTSCH_RULES"] = saved_rules
        os.chmod(book, 0o600)


def installer_checks():
    """The installer must never unlink its own source.

    With CLAUDE_CONFIG_DIR resolving to the repository, link() unlinked the
    destination and symlinked it to the source, which were the same path: the
    hook and bdw became self-referential symlinks and 32 KB of working code was
    gone.
    """
    print("install.py: does not eat the repository")
    install = load(REPO / "scripts" / "install.py")
    with tempfile.TemporaryDirectory(prefix="bd-install-") as tmp:
        src = Path(tmp) / "thing.py"
        src.write_text("# content\n")
        before = src.read_text()
        install.link(src, src)
        # And under a differently-cased path, because macOS is case-insensitive
        # and the first version of the guard compared resolve() STRINGS: /x/Dir
        # and /x/DIR are one file and two strings, so it destroyed the source
        # exactly as before.
        cased = Path(tmp) / "sub"
        cased.mkdir()
        real = cased / "thing.py"
        real.write_text("# content\n")
        install.link(real, Path(str(cased).replace("sub", "SUB")) / "thing.py")
        check("linking through a differently-cased path leaves it intact",
              real.is_file() and not real.is_symlink(),
              "symlink" if real.is_symlink() else "ok")
        check("linking a file onto itself leaves it intact",
              src.is_file() and not src.is_symlink() and src.read_text() == before,
              "symlink" if src.is_symlink() else "ok")
        # Both checks above assert that the SOURCE survived, which an installer
        # that installs nothing satisfies perfectly: replacing link()'s body
        # with `return dst` left this whole function green. The guard against
        # eating the repository has to be paired with the thing it guards, or
        # the safest possible installer is one that does not work.
        target = Path(tmp) / "elsewhere" / "thing.py"
        install.link(src, target)
        check("linking to a distinct path creates the link",
              target.is_symlink() and target.resolve() == src.resolve(),
              f"symlink={target.is_symlink()}, "
              f"{target.resolve() if target.exists() else 'missing'}")


def session_lifetime_checks(tmp):
    """A long session, end to end, through the real hook as a subprocess.

    Everything else here checks one turn. This checks a SESSION, because the
    defect it exists for only appears after dozens of turns: the full rulebook
    went in once and the session was marked served for ever, which assumes the
    first injection is still in front of the model. After a compaction it is
    not. A nine-hour session in this repository degraded exactly that way --
    wrong l-vocalisation, invented compounds -- with the hook firing correctly
    on every single turn and sending 1.5 KB that no longer had 9 KB behind it.

    No unit test was ever going to find that. It is not visible in one call.
    """
    print("hook: a long session, end to end")
    gate = load(HOOK)
    cfg = tmp / "lifetime"
    turns = []
    for i in range(gate.REFRESH_AFTER + 3):
        ctx, err = run_hook("Chasch mer das erkläre?", "lifetime-1", cfg)
        if ctx is None:
            check(f"the hook runs on turn {i + 1}", False,
                  (err or "").strip().splitlines()[-1][:120])
            return
        turns.append(len(ctx))

    # Derived, not a cliff. The checklist roughly doubled today and 4000 now
    # sits 899 characters above it; one more rule of comparable size would make
    # every checklist turn count as "full" and quietly invert this whole group.
    cutoff = (min(turns) + max(turns)) / 2
    full = [i for i, n in enumerate(turns, 1) if n > cutoff]
    check("the first turn gets the full rulebook", full and full[0] == 1,
          f"full injections on turns {full}")
    # Relative to the full injection, not a magic constant: 2500 stood here
    # and had to be edited every time the checklist gained a rule, which makes
    # the check a thing to maintain rather than a thing that holds.
    short = max(turns) / 2
    check("the turns in between get the checklist",
          all(0 < n < short for n in turns[1:gate.REFRESH_AFTER]),
          f"turns 2..{gate.REFRESH_AFTER}: {sorted(set(turns[1:gate.REFRESH_AFTER]))}")
    # The one that matters. Without a refresh this list is [1] and every later
    # turn in a nine-hour session is running on a checklist alone.
    check(f"the rulebook comes back within {gate.REFRESH_AFTER + 2} turns",
          len(full) >= 2, f"full injections on turns {full}")
    check("and the counter restarts after it does",
          len(full) >= 2 and full[1] - full[0] == gate.REFRESH_AFTER + 1,
          f"gap of {full[1] - full[0] if len(full) > 1 else 0} turns")
    # The reset direction, which nothing looked at. Resetting only on the FIRST
    # injection and never on a refresh left this group green while the hook
    # sent 12 KB on every prompt from turn 27 to the end of the session: the
    # check printed "full injections on turns [1, 27, 28]" and called it ok.
    runs = [b for a, b in zip(full, full[1:]) if b - a == 1]
    check("and never twice in a row", not runs, f"back-to-back at {runs}")
    # Read back what is actually on disk, rather than inferring it.
    state = next((f for f in (cfg / "cache" / "berndeutsch-gate").rglob("*")
                  if f.is_file()), None)
    if check("the count is on disk after a refresh", state is not None):
        # Turns since the last full injection, derived. Hardcoding it wrong
        # was the first thing this check did.
        want = str(len(turns) - full[-1]) if full else "?"
        check("and the refresh reset it", state.read_text().strip() == want,
              f"marker holds {state.read_text().strip()!r}, expected {want}")
    # A turn that injects nothing must not age the session towards a refresh.
    cfg2 = tmp / "lifetime2"
    run_hook("Chasch mer das erkläre?", "lifetime-2", cfg2)
    for _ in range(gate.REFRESH_AFTER + 2):
        run_hook("Please review the deployment log.", "lifetime-2", cfg2)
    after, _ = run_hook("Chasch mer no öppis säge?", "lifetime-2", cfg2)
    check("English turns in between do not age the session",
          0 < len(after or "") < short, f"{len(after or '')} chars")
    # And an older session, whose marker is an empty file, keeps its budget
    # rather than being handed the rulebook twice in a row.
    cfg3 = tmp / "lifetime3"
    run_hook("Chasch mer das erkläre?", "lifetime-3", cfg3)
    marker = next((p for p in (cfg3 / "cache" / "berndeutsch-gate").rglob("*")
                   if p.is_file()), None)
    if check("the session marker was written", marker is not None):
        marker.write_text("")
        again, _ = run_hook("Chasch mer no öppis säge?", "lifetime-3", cfg3)
        check("a marker from an older version still counts as served",
              0 < len(again or "") < short, f"{len(again or '')} chars")


def checklist_fidelity_checks():
    """The checklist must not lose a rule the rulebook calls decisive.

    The checklist is a lossy compression of the rulebook and it is what is in
    front of the model most of the time. Its l-vocalisation line carried one of
    the three cases and dropped the words BEFORE A CONSONANT and AT THE END OF
    A WORD, which is the half that decides Regel -> Regu. The rulebook says in
    its own text that this boundary is where most mistakes happen, so the
    example words are read out of the RULEBOOK and required in the checklist
    rather than listed here, where they would be one more copy to drift.
    """
    print("checklist: does not lose the rulebook's own examples")
    gate = load(HOOK)
    try:
        book = (REPO / "rules" / "schrybwys.md").read_text(encoding="utf-8")
    except OSError as exc:
        # This group runs before ten others. An unreadable rulebook used to
        # take all of them down with it, 43 checks earlier than the old suite.
        check("the rulebook is readable", False, str(exc))
        return
    section = book.split("**l-vocalisation**", 1)
    if not check("the rulebook still has an l-vocalisation section",
                 len(section) > 1):
        return
    body = section[1].split("\n---", 1)[0]
    examples = set(re.findall(r"`([^`]+)`", body))
    # One from each of the three cases the rulebook numbers, so a checklist
    # that keeps only the easy case fails.
    for case, want in (("before a consonant or at the end of a word",
                        {"aut", "Gäud", "viu"}),
                       ("a double ll", {"wöue", "aui"}),
                       ("a single l between vowels", {"hole", "Zahle", "male"})):
        present = sorted(want & examples)
        if not check(f"the rulebook illustrates: {case}", present, str(present)):
            continue
        # On word boundaries. As a bare substring, `aut` was satisfied by
        # "Anlaut" and `hole` by "the whole word", so deleting either from the
        # l-vocalisation line left the check reporting "missing []".
        missing = [w for w in present
                   if not re.search(rf"(?<!\w){re.escape(w)}(?!\w)",
                                    gate.CHECKLIST)]
        check(f"and the checklist keeps those examples: {case}", not missing,
              f"missing {missing}")
    # And the two things that went wrong in a real session.
    lowered = gate.CHECKLIST.lower()
    check("the checklist says an l before a consonant or at a word end vocalises",
          "end of a word" in lowered and "before a consonant" in lowered)
    check("and tells the model not to invent a compound",
          "invent" in lowered and "compound" in lowered)
    check("and that a known word beats the rule that predicts otherwise",
          "reglä" in lowered and "not regu" in lowered,
          "Regel gives Reglä; Regu was shipped as the flagship example")
    # The rulebook calls this one "a principle of the system" in its own words,
    # and the checklist carried nothing about it at all, which is why it never
    # reached the model: Session came back as Sässion and Test as Tescht for a
    # whole session. Anything the rulebook calls a principle has to survive the
    # compression.
    principles = re.findall(r"\*\*([^*]+)\*\* This is a principle of the system",
                            book.replace("\n", " "))
    if check("the rulebook still names its principles", principles, str(principles)):
        check("the checklist keeps the loanword principle",
              "loanword" in lowered and "test not tescht" in lowered,
              "an English word is not respelled to match how it is said")
    # THREE copies, not two. The compact block is the artefact the README
    # tells people to paste into ChatGPT, and it received none of today's
    # rules while the README went on calling it "the same rules" -- the
    # identical defect that caused the session these rules came out of,
    # reproduced one file over, in the copy aimed at everyone who is not
    # using Claude Code.
    compact = (REPO / "rules" / "schrybwys-compact.md").read_text(encoding="utf-8")
    for rule, word in (("loanwords keep their spelling", "Lehnwörter"),
                       ("the ein- prefix", "iichoufe"),
                       ("the plural umlaut", "mir stöh"),
                       ("the dative possessive", "mim"),
                       ("lexical exceptions", "Reglä"),
                       ("velarisation", "Ching")):
        check(f"the compact block carries {rule}", word in compact, f"«{word}»")
    # And it must not still teach the form the rulebook now forbids.
    # It may NAME the wrong form as wrong; it may not prescribe it. The first
    # version of this check died on the «nid «Regu»» in the line that forbids
    # it, which is the second time today a check tripped over its own
    # counter-example.
    prescribes = [ln for ln in compact.splitlines()
                  if re.search(r"(?<!\w)Regu(?!\w)", ln) and "nid" not in ln]
    check("and does not still prescribe Regu", not prescribes,
          "; ".join(prescribes) or "only ever named as the wrong form")

    # Every rule added because a native speaker corrected the model. They are
    # the class no automated check finds on its own, so once found they get
    # pinned in both texts rather than in one.
    for rule, word in (("ein -> i", "iheimisch"),
                       ("the plural umlaut on short verbs", "schtöh"),
                       ("the dative possessive", "mim"),
                       # The rule predicted Regu and the word is Reglä. It had
                       # been written into BOTH texts as the flagship example
                       # of l-vocalisation before a speaker said otherwise.
                       ("the lexical exception Reglä", "Reglä"),
                       ("the three genders of the numeral two", "zwe Manne")):
        check(f"the rulebook and the checklist both carry {rule}",
              word in book and word in gate.CHECKLIST, f"«{word}»")


def citation_checks():
    """The cited titles must agree with each other across files.

    Zingg's document was corrected in NOTICE and left wrong in rules/, so the
    repository cited one document under two titles for a whole round.
    """
    print("citations: consistency across files")
    titles = {
        "usschpraach-naach": "Zingg, the aussprach-nah document",
        "schriftsprach-nach": "Pinheiro-Weber, the schriftsprach-nah document",
    }
    wrong = "uussprach-nach"
    for path in (REPO / "NOTICE", REPO / "rules" / "schrybwys.md",
                 REPO / "rules" / "schrybwys-compact.md", REPO / "README.md"):
        body = path.read_text(encoding="utf-8")
        check(f"{path.name} does not use the old wrong Zingg title",
              wrong not in body)
        if "Zingg" in body:
            check(f"{path.name} cites Zingg by the document's own title",
                  "usschpraach-naach" in body)
    check("the correct title is recorded somewhere",
          any(t in (REPO / "NOTICE").read_text(encoding="utf-8") for t in titles))

    # The licence split was stated in three files as "code MIT, rules/ CC
    # BY-SA", and the checklist embedded in the hook is a copy of rules/ in a
    # file all three called MIT. Each statement of the split now names it, and
    # so does the hook, in the comment that stands directly on the string.
    print("licence: every statement of the split names the checklist")
    for path in (REPO / "LICENSE", REPO / "NOTICE", REPO / "README.md"):
        paragraphs = path.read_text(encoding="utf-8").split("\n\n")
        # Behind the name, not anywhere in the paragraph: the README's names
        # the licence of rules/ first, so a sentence that calls the checklist
        # MIT stood next to it and passed.
        check(f"{path.name} says the checklist in the hook is CC BY-SA 4.0",
              any("CC BY-SA 4.0" in " ".join(p.partition("CHECKLIST")[2].split())
                  for p in paragraphs))
    above = HOOK.read_text(encoding="utf-8").split('CHECKLIST = """')[0]
    comment = []
    for line in reversed(above.splitlines()):
        if not line.startswith("#"):
            break
        comment.append(line)
    check("the hook says so on the checklist itself",
          "CC BY-SA 4.0" in " ".join(comment), f"{len(comment)} comment line(s)")

    # The rulebook prescribed the doubled participle and then, ten lines later,
    # taught the undoubled one in its own grammar example, in all three copies
    # at once. A rulebook whose stated golden rule is "be consistent" cannot
    # contradict itself in its own examples.
    print("rulebook: does not contradict itself")
    overlap = load(REPO / "scripts" / "pdf-overlap")
    for path in (REPO / "rules" / "schrybwys.md",
                 REPO / "rules" / "schrybwys-compact.md", HOOK):
        # The rules TEXT only. For the hook that is the embedded CHECKLIST: its
        # surrounding comments discuss the German "im Gange" on purpose, and
        # matching those would be a check that can only be satisfied by
        # deleting the explanation of why the marker was demoted.
        body, _ = overlap.rules_text(path, path.read_text(encoding="utf-8"))
        # Assert the prescription is present rather than using it as a guard.
        # As a guard, deleting `ggange` altogether SKIPPED the check instead of
        # failing it, so the way to make this pass was to remove the rule.
        if not check(f"{path.name} prescribes the doubled participle",
                     "ggange" in body):
            continue
        stray = re.findall(r"(?<!\w)gange\b", body)
        check(f"{path.name} teaches the doubled participle everywhere",
              not stray, f"{len(stray)} undoubled use(s)")


def classifier_checks():
    """The detector's measured recall and precision, not an opinion about it.

    scripts/evaluate.py scores the hook against corpus/labelled.tsv. It is
    invoked here so a change that quietly makes the classifier worse fails the
    ordinary suite rather than being noticed three review rounds later, which
    is exactly what happened: sixteen rounds of review chased false positives
    until precision reached 100%, while recall sat at 82.7% and nobody had
    measured it. Every miss is silent, so nothing was ever going to report it.
    """
    print("classifier: measured against the labelled set")
    proc = subprocess.run([sys.executable, str(REPO / "scripts" / "evaluate.py"),
                           "--gate"], capture_output=True, text=True,
                          cwd=str(REPO), timeout=300)
    for line in proc.stdout.splitlines():
        if line.strip().startswith(("recall", "precision", "GATE FAILED")):
            print("  " + line.strip())
    check("the classifier meets its recorded floor", proc.returncode == 0,
          proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else
          proc.stderr.strip()[:120])


def readme_number_checks():
    """Numbers the README states about files must be recomputed, not trusted.

    The compact block grew by two characters in an ordinary edit and the README
    kept quoting the old figure, in two places. A number about a file is the
    same kind of claim as NOTICE's quoted measurement: it rots silently, and the
    only defence is to compute it here.
    """
    print("README: stated numbers")
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    compact = (REPO / "rules" / "schrybwys-compact.md").read_text(encoding="utf-8")
    # What the README tells a reader to paste: everything below the `---`.
    block = compact.split("---", 1)[1].strip()
    check(f"the compact block is described as {len(block)} characters",
          f"{len(block)}-character" in readme
          and f"in {len(block)} characters" in readme,
          f"actually {len(block)}")
    stale = sorted({n for n in re.findall(r"\b(1\d{3})[- ]char", readme)
                    if n != str(len(block))})
    check("no other character count is quoted for it", not stale, str(stale))

    # The two injection sizes the diagram and the cost paragraph quote. These
    # are what a reader is deciding on, and they move whenever the rulebook or
    # the preamble is edited: the compact block already drifted by two
    # characters and was quoted stale in two places. Measured through
    # build_context, so what is checked is what is actually sent.
    gate = load(HOOK)
    # In an empty config directory, or the machine's own overlays join in: this
    # measured 12,165 characters on the author's laptop against the 9,243 a
    # fresh install sends, because build_context appends every personal
    # berndeutsch-schrybwys.md it finds. The README documents what the package
    # does, not what one machine does with it.
    with tempfile.TemporaryDirectory(prefix="bd-sizes-") as empty:
        saved = {k: os.environ.get(k) for k in
                 ("CLAUDE_CONFIG_DIR", "BERNDEUTSCH_RULES", "BERNDEUTSCH_IDIOLECT")}
        try:
            os.environ["CLAUDE_CONFIG_DIR"] = empty
            os.environ.pop("BERNDEUTSCH_RULES", None)
            os.environ.pop("BERNDEUTSCH_IDIOLECT", None)
            # HOOK.parent, which is what main() passes: the hook's DIRECTORY,
            # not the file. Passing the file found the rulebook but not bdw,
            # and quietly measured 311 characters short.
            full, emitted = gate.build_context(HOOK.parent, True, None)
            short, _ = gate.build_context(HOOK.parent, False, None)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    # build_context returns (text, emitted). Taking len() of the tuple gave a
    # confident 2 characters for both, which is the shape of mistake this whole
    # section exists to catch, so it is asserted rather than assumed.
    if check("the full injection really carries the rulebook", emitted
             and len(full) > 4000, f"{len(full):,} chars, emitted={emitted}"):
        # A TOLERANCE, not an exact rounded figure. The injected text names bdw
        # by absolute path, so the size depends on where the repository sits on
        # disk: the same content measured 1,498 characters under the author's
        # home and 1,480 under /tmp, which straddles the boundary between "1.4
        # KB" and "1.5 KB". An assertion whose verdict turns on the length of a
        # checkout path is the environment-dependent kind this file keeps
        # removing. "about" is the README's own word, and 10% is what it can
        # honestly mean; that still fails on a rulebook or checklist that has
        # materially changed size, which is the drift being guarded against.
        # The figures are READ OUT of the diagram, not written here. They were
        # hardcoded, so editing the README to "about 2 KB" left this asserting
        # the old 1.5 and failing on the README's own new, correct number --
        # a check that has to be edited in step with the thing it checks is a
        # second copy of that thing.
        for label, pattern in (
                ("the full rulebook",
                 r"inject the FULL rulebook<br/>about ([\d.]+) KB"),
                ("the checklist",
                 r"inject the short checklist<br/>about ([\d.]+) KB")):
            size = len(full) if "FULL" in pattern else len(short)
            found = re.search(pattern, readme)
            if not check(f"the diagram states a size for {label}", found is not None):
                continue
            want = float(found.group(1))
            check(f"and {want} KB is within 10% of the {size:,} it sends",
                  abs(size / 1024 - want) <= want / 10,
                  f"{size / 1024:.2f} KB measured")
        # The cost paragraph quotes the same pair to one and zero decimals.
        # Both are read back out of the README and measured, rather than
        # rebuilt as a string that has to match character for character.
        stated = re.search(r"costs ([\d.]+) KB rather than (\d+) KB", readme)
        if check("the cost paragraph quotes a pair of sizes", stated is not None):
            for got, want in ((len(short), float(stated.group(1))),
                              (len(full), float(stated.group(2)))):
                check(f"and {want} KB is within 10% of the {got:,} it sends",
                      abs(got / 1024 - want) <= want / 10,
                      f"{got / 1024:.2f} KB measured")
    # And the window size, which the diagram states twice in words.
    check("the README states the window the hook actually uses",
          readme.count(f"first {gate.SCAN_HEAD} + last {gate.SCAN_TAIL}") == 1
          and f"first and last {gate.SCAN_HEAD} characters" in readme,
          f"{gate.SCAN_HEAD}/{gate.SCAN_TAIL}")

    # The diagram states the two thresholds in words, and words rot the same way
    # numbers do. It said "two supporting markers", which reads as two
    # OCCURRENCES; the hook counts distinct ones, and "the same supporting
    # marker twice" is a probe in evaluate.py precisely because it must stay
    # silent. Each threshold is spelled out here and matched against the
    # constant, so changing MIN_SUPPORTING without changing the diagram fails.
    numbers = {2: "two", 3: "three"}
    supporting = numbers.get(gate.MIN_SUPPORTING, str(gate.MIN_SUPPORTING))
    weak_only = numbers.get(gate.MIN_WEAK_ONLY, str(gate.MIN_WEAK_ONLY))
    check("the diagram states the supporting threshold, and that it is distinct",
          f"{supporting} DIFFERENT supporting markers" in readme,
          f"MIN_SUPPORTING = {gate.MIN_SUPPORTING}")
    check("and the collision-prone threshold",
          f"{weak_only} if all are collision-prone" in readme,
          f"MIN_WEAK_ONLY = {gate.MIN_WEAK_ONLY}")
    # ONE name for one set. The prose explained it as "collision-prone" and the
    # diagram called it "weak", which is the hook's variable name; two reviewers
    # in a row read that as two different sets and reported the diagram as
    # wrong. The README uses the descriptive name throughout, and this check
    # stops the code's name from leaking back into it.
    stray = [n for n, line in enumerate(readme.splitlines(), 1)
             if re.search(r"\bweak\b", line)]
    check("the README does not also call that set weak", not stray,
          f"lines {stray}")
    # And a marker the README names as belonging to it has to belong to it.
    for word in re.findall(r"`(\w+)` itself IS collision-prone", readme):
        check(f"the README calls {word!r} collision-prone and the hook agrees",
              word in gate.WEAK, f"WEAK={word in gate.WEAK}")

    # The classifier's scores must not be stated as a current fact anywhere the
    # tool is described, because they move on every corpus edit. The README
    # published "100% and 100%" while evaluate.py printed 93.0% and 95.7%, and
    # four independent reviewers reported it in one round. Historical figures
    # are fine when they are marked as history; a bare percentage next to the
    # word precision or recall is not.
    #
    # Guard the guard, twice over. A loop over no matching lines checks nothing
    # and says nothing: rewording the README to "recall and precision" and
    # "mutation-testing score" made all four lines vanish from the output and
    # let it publish an invented 100%. So the phrase has to be PRESENT, and
    # then every line carrying it has to be clean.
    for phrase, what in (("precision and recall", "the score in the diagram"),
                         ("mutation score", "the mutation score")):
        lines = [(n, ln) for n, ln in enumerate(readme.splitlines(), 1)
                 if phrase in ln.lower()]
        if not check(f"the README still describes {what}", bool(lines),
                     f"{len(lines)} line(s) say {phrase!r}"):
            continue
        for line_no, line in lines:
            check(f"README:{line_no} does not fix {what}",
                  not re.search(PERCENTAGE, line), line.strip()[:70])


def main():
    ap = argparse.ArgumentParser(prog="selftest", description=__doc__.splitlines()[0])
    ap.add_argument("--online", action="store_true",
                    help="also check bdw against berndeutsch.ch")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="bd-selftest-") as tmp:
        hook_checks(Path(tmp))
        session_lifetime_checks(Path(tmp))
    checklist_fidelity_checks()
    bdw_offline_checks()
    corpus_checks()
    packaging_checks()
    overlap_checks()
    citation_checks()
    installer_checks()
    config_dir_checks()
    mutation_order_checks()
    readme_number_checks()
    classifier_checks()
    if args.online:
        notice_online_checks()
        bdw_online_checks()
    else:
        print("bdw: skipping the network checks (pass --online to run them)")

    print()
    if SKIPPED:
        # Reported, never fatal. These are checks that could not run, not
        # checks that found something.
        print(f"{len(SKIPPED)} check(s) skipped:")
        for name in SKIPPED:
            print(f"  - {name}")
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    print("all checks passed" + (f", {len(SKIPPED)} skipped" if SKIPPED else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
