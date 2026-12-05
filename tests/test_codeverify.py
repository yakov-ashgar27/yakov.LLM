"""Code blocks in answers: only real code is shown as a quote (3.2.1)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from yakovllm import trust  # noqa: E402
from yakovllm.codeverify import FenceGate, Verifier, norm  # noqa: E402
from yakovllm.search import Index  # noqa: E402

PY = '''class BlobStore:
    def __init__(self, root):
        self.root = root

    def _path(self, storage_key: str) -> Path:
        if not storage_key.isalnum():
            raise ValueError("bad storage key")
        return self.root / storage_key[:2] / storage_key

    def put(self, storage_key, data):
        p = self._path(storage_key)
        p.parent.mkdir(parents=True, exist_ok=True)  # one folder per prefix
        p.write_bytes(data)
        return p
'''
TS = '''export function useAuth(): AuthValue {
  const v = useContext(Ctx);
  if (!v) throw new Error("useAuth outside AuthProvider");
  return v;
}
'''


def ix():
    kb = {"repos": [{"key": "docmind", "owner": "me", "name": "DocMind", "branch": "main", "commit": "abc1234"},
                    {"key": "fit", "owner": "me", "name": "fit", "branch": "main", "commit": "def5678"},
                    {"key": "other", "owner": "me", "name": "other", "branch": "main", "commit": "0000000"}],
          "chunks": [{"id": "d1", "repo": "docmind", "path": "backend/crypto.py", "start": 1, "end": 14, "title": "crypto", "kind": "code", "text": PY},
                     {"id": "f1", "repo": "fit", "path": "client/src/auth/AuthContext.tsx", "start": 88, "end": 92, "title": "auth",
                      "kind": "code", "text": TS},
                     {"id": "o1", "repo": "other", "path": "x.py", "start": 1, "end": 1, "title": "x", "kind": "code", "text": "SECRET_ONLY_HERE = 1"}]}
    return Index(kb)


def check(body, repos=("docmind", "fit"), lang="python"):
    return Verifier(ix(), list(repos)).check(lang, body)


# ---- exact and formatting-only differences: verified
def test_exact_quote_is_verified_with_its_location():
    r = check('    def _path(self, storage_key: str) -> Path:\n        if not storage_key.isalnum():\n            raise ValueError("bad storage key")\n')
    assert (r["status"], r["path"], r["start"], r["end"]) == ("verified", "backend/crypto.py", 5, 7)


def test_indentation_and_quote_style_and_spacing_dont_matter():
    r = check("def _path(self,storage_key:str)->Path:\n  if not storage_key.isalnum():\n    raise ValueError('bad storage key')\n")
    assert r["status"] == "verified"


def test_a_comment_the_model_added_makes_it_not_an_exact_quote():
    r = check('        if not storage_key.isalnum():  # only letters and digits\n            raise ValueError("bad storage key")\n'
              '        return self.root / storage_key[:2] / storage_key\n')
    assert r["status"] == "corrected" and "only letters" not in r["real"]
    r = check('# inside BlobStore\n        if not storage_key.isalnum():\n            raise ValueError("bad storage key")\n')
    assert r["status"] == "corrected"


def test_real_comments_are_quoted_and_a_changed_comment_is_not():
    ok = '        p.parent.mkdir(parents=True, exist_ok=True)  # one folder per prefix\n        p.write_bytes(data)\n'
    assert check(ok)["status"] == "verified"
    assert check(ok.replace("per prefix", "per user"))["status"] in ("corrected", "example")


def test_blank_lines_in_the_file_between_quoted_lines_are_fine():
    r = check("        return self.root / storage_key[:2] / storage_key\n    def put(self, storage_key, data):\n")
    assert r["status"] == "verified"


def test_typescript_quote_is_verified():
    r = check('export function useAuth(): AuthValue {\n  const v = useContext(Ctx);\n  if (!v) throw new Error("useAuth outside AuthProvider");\n',
              lang="tsx")
    assert (r["status"], r["start"]) == ("verified", 88)


# ---- partial quotes
def test_partial_quote_with_ellipsis_is_partial():
    r = check('    def _path(self, storage_key: str) -> Path:\n        ...\n        return self.root / storage_key[:2] / storage_key\n')
    assert (r["status"], r["start"], r["end"]) == ("partial", 5, 8)


def test_partial_quote_with_comment_ellipsis_in_ts():
    r = check('export function useAuth(): AuthValue {\n  // ...\n  return v;\n', lang="ts")
    assert r["status"] == "partial"


def test_skipping_lines_without_an_ellipsis_is_not_an_exact_quote():
    r = check('    def _path(self, storage_key: str) -> Path:\n        return self.root / storage_key[:2] / storage_key\n')
    assert r["status"] in ("corrected",)


# ---- changed code: never verified, replaced by the real code
def test_changed_return_line_is_corrected_with_the_real_lines():
    r = check('    def _path(self, storage_key: str) -> Path:\n        if not storage_key.isalnum():\n            raise ValueError("bad storage key")\n'
              '        return self.root / f"{storage_key}.enc"\n')
    assert r["status"] == "corrected" and "storage_key[:2]" in r["real"] and ".enc" not in r["real"]


def test_changed_message_is_corrected():
    r = check('        if not storage_key.isalnum():\n            raise ValueError("invalid storage key")\n        return self.root / storage_key[:2] / storage_key\n')
    assert r["status"] == "corrected" and '"bad storage key"' in r["real"]


def test_changed_condition_is_corrected():
    r = check('        if not storage_key.isalpha():\n            raise ValueError("bad storage key")\n        return self.root / storage_key[:2] / storage_key\n')
    assert r["status"] == "corrected"


def test_dropped_type_annotation_is_not_exact():
    r = check('export function useAuth() {\n  const v = useContext(Ctx);\n  if (!v) throw new Error("useAuth outside AuthProvider");\n  return v;\n}\n',
              lang="tsx")
    assert r["status"] == "corrected" and "AuthValue" in r["real"]


def test_invented_line_inside_a_real_quote_is_corrected():
    r = check('    def put(self, storage_key, data):\n        p = self._path(storage_key)\n        logger.info("writing blob %s", storage_key)\n'
              '        p.write_bytes(data)\n')
    assert r["status"] == "corrected" and "logger" not in r["real"]


# ---- code that doesn't exist: an example, never a quote
def test_code_that_does_not_exist_is_an_example():
    r = check('if db.scalar(select(m.User).where(m.User.email == data.email.lower())):\n    raise HTTPException(409, "email taken")\n')
    assert r["status"] == "example"


def test_single_invented_line_is_an_example():
    assert check('raise RuntimeError("ratelimit: never yielded a token")\n')["status"] == "example"


def test_code_from_a_project_not_in_play_is_not_verified():
    assert check("SECRET_ONLY_HERE = 1\n", repos=("docmind",))["status"] == "example"


def test_commands_and_diagrams_are_examples():
    v = Verifier(ix(), ["docmind"])
    for lang, body in (("bash", "docker compose up --build\n"), ("mermaid", "A --> B\n"), ("env", "DATABASE_URL=postgres://x\n")):
        out, info = v.render(f"```{lang}\n", body, "```", False)
        assert info["status"] == "example" and out.startswith("ⓘ Example")


# ---- rendering
def test_labels_in_hebrew_and_english_and_corrected_block_drops_the_fake_code():
    v = Verifier(ix(), ["docmind"])
    out, _ = v.render("```python\n", '        if not storage_key.isalnum():\n            raise ValueError("bad storage key")\n', "```", True)
    assert out.startswith("✓ ציטוט מאומת מהקוד: [backend/crypto.py:6–7](https://github.com/me/DocMind/blob/main/backend/crypto.py#L6-L7)")
    out, _ = v.render("```python\n", '        if not storage_key.isalnum():\n            raise ValueError("bad storage key")\n'
                      '        return self.root / f"{storage_key}.enc"\n', "```", False)
    assert out.startswith("⚠ The code written here did not match the real code") and ".enc" not in out
    out, _ = v.render("```python\n", "x = compute()\n", "```", True)
    assert out.startswith("ⓘ דוגמה שנכתבה בתשובה, לא ציטוט מהקוד:")


def test_attached_file_quotes_are_verified_against_the_attachment():
    v = Verifier(ix(), [], extra={("upload", "notes.py"): "def a():\n    return 42\n"})
    assert v.check("python", "def a():\n    return 42\n")["status"] == "verified"


def test_normalization_keeps_real_differences():
    assert norm("x = f(a, b)") == norm("x=f(a,b)") and norm("x = f(a, b)") != norm("x = f(b, a)")
    assert norm("x = 1  # call") != norm("x = 1")   # comments count


# ---- the streaming gate: a block is never sent before it is checked
def test_gate_holds_a_block_until_it_is_complete_and_checked():
    g = FenceGate(Verifier(ix(), ["docmind"]), he=False)
    sent = []
    for piece in ["Here is the check:\n", "```py", "thon\n        if not storage_key.isa", "lnum():\n", '            raise ValueError("bad storage key")\n',
                  "``", "`\nDone."]:
        sent.append(g.feed(piece))
        so_far = "".join(sent)
        assert "isalnum" not in so_far or "✓ Verified quote" in so_far   # never the raw block alone
    sent.append(g.flush())
    text = "".join(sent)
    assert text.startswith("Here is the check:\n✓ Verified quote from the code:") and text.endswith("Done.")
    assert g.blocks[0]["status"] == "verified"


def test_gate_checks_a_block_left_open_at_the_end():
    g = FenceGate(Verifier(ix(), ["docmind"]), he=False)
    text = g.feed("Look:\n```python\nraise RuntimeError('made up')\n") + g.flush()
    assert "ⓘ Example" in text and g.blocks[0]["status"] == "example"


def test_gate_removes_the_models_copy_of_the_verdict_lines():
    lead = trust.lead({"verdict": "INSUFFICIENT EVIDENCE", "ranked": [], "conflicts": [], "evidence": []}, False)
    g = FenceGate(None, he=False, lead=lead)
    text = g.feed("**⚪ Not enough evidence** · There isn't enough evidence.\n\n⚠ Conflicting evidence: x.\n\nThe real answer starts here.") + g.flush()
    assert text == "The real answer starts here." and g.removed_lead_lines == 2


def test_gate_removes_words_in_an_unrelated_script():
    g = FenceGate(None, he=True)
    text = g.feed("מפתח באורך 32 بايت ב-Base64.") + g.flush()
    assert "بايت" not in text and g.removed_foreign == 1


def test_block_inside_a_list_keeps_its_indentation():
    g = FenceGate(Verifier(ix(), ["docmind"]), he=False)
    text = g.feed("1. Step:\n   ```python\n   raise ValueError(\"bad storage key\")\n   ```\n") + g.flush()
    assert "   ✓ Verified quote" in text and "   ```python" in text


# ---- links
def test_links_are_repaired_or_removed():
    i = ix()
    bad = "[cfg](https://github.com/me/DocMind/blob/main/DocMind/blob/main/backend/crypto.py#L6)"
    text, fixed, removed = trust.fix_links(bad, i)
    assert fixed == 1 and text == "[cfg](https://github.com/me/DocMind/blob/main/backend/crypto.py#L6)"
    text, fixed, removed = trust.fix_links("[x](https://github.com/me/DocMind/blob/main/nope/missing.py)", i)
    assert removed == 1 and text == "x"
    text, _, _ = trust.fix_links("[c](https://github.com/me/DocMind/blob/main/backend/crypto.py#L900)", i)
    assert text.endswith("crypto.py)")


def test_gate_drops_a_repeated_verdict_streamed_in_small_pieces():
    lead = "**⚪ Not enough evidence** · x\n\n"
    body = ("**⚪ Not enough evidence** · There isn't enough evidence.\n\n⚠ Conflicting evidence: two hypotheses (error 17.5 / validation 15.0).\n\n"
            "Hypotheses by strength of evidence: 1) error, 2) validation.\n\n---\n\nThe answer.")
    g = FenceGate(None, he=False, lead=lead)
    text = "".join(g.feed(body[i:i + 7]) for i in range(0, len(body), 7)) + g.flush()
    assert text == "---\n\nThe answer." and g.removed_lead_lines == 3


def test_gate_starts_streaming_at_once_when_the_model_doesnt_repeat_the_verdict():
    g = FenceGate(None, he=False, lead="**🟡 x** · y\n\n")
    assert g.feed("The error comes from") == "The error comes from"


def test_messages_quoted_in_the_text_must_be_in_the_code():
    i = ix()
    text = 'The server raises the error "bad storage key" for such keys. It then returns the message "email already taken" to the client.'
    r = trust.review(text, None, [{"repo": "docmind", "path": "backend/crypto.py", "text": ""}], ix=i)
    assert r["stats"]["quotes_not_in_code"] == 1
    assert '"email already taken" (not in the code)' in r["text"] and '"bad storage key" for' in r["text"]
    he = 'השרת מחזיר את ההודעה "האימייל כבר תפוס" ללקוח.'
    r = trust.review(he, None, [{"repo": "docmind", "path": "backend/crypto.py", "text": ""}], ix=i)
    assert '"האימייל כבר תפוס" (לא נמצא בקוד)' in r["text"]


GENERIC = '''export interface Diagnosis {
  status: string;
  title: string;
  explanation: string;
}

export interface Anomaly {
  severity: number;
  title: string;
  explanation: string;
}
'''


def _ix2():
    kb = {"repos": [{"key": "w", "owner": "me", "name": "w", "branch": "main", "commit": "1"}],
          "chunks": [{"id": "a", "repo": "w", "path": "types.ts", "start": 1, "end": 11, "title": "t", "kind": "code", "text": GENERIC},
                     {"id": "b", "repo": "w", "path": "copy/types.ts", "start": 1, "end": 11, "title": "t", "kind": "code", "text": GENERIC}]}
    return Index(kb)


def test_common_lines_alone_never_make_a_correction():
    # only generic field lines match: they occur in two interfaces -> not "the real code of this place"
    r = Verifier(_ix2(), ["w"]).check("ts", "  severity: Exclude<Health, 'OK'>;\n  title: string;\n  explanation: string;\n  logger.debug(1)\n")
    assert r["status"] == "example" and "specific" in r["reason"]


def test_a_quote_that_names_another_function_is_not_corrected_into_this_one():
    i = ix()
    r = Verifier(i, ["docmind"]).check("python", "def store_blob(self, storage_key, data):\n        p = self._path(storage_key)\n"
                                                  "        p.parent.mkdir(parents=True, exist_ok=True)  # one folder per prefix\n        p.write_bytes(data)\n")
    assert r["status"] == "example" and "names store_blob" in r["reason"]


def test_identical_copies_are_named():
    v = Verifier(_ix2(), ["w"])
    out, info = v.render("```ts\n", "export interface Anomaly {\n  severity: number;\n  title: string;\n", "```", False)
    assert info["status"] == "verified" and "the same code is also in `" in out
