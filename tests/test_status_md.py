import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import status_md as s

SEED = """# Job Copilot

Line: Career and portfolio
Folder: C:\\Projects\\job-copilot

## Current goal
Local job hunt app.

## Open items
- write RAG and extraction case study
- [ ] ship the alerts (due 2026-12-20) [chat](https://claude.ai/chat/abc)
- [x] old thing

## Next up
- something

_Seeded from CG's project list on 2026-12-11._
"""

NONE = """# Dining

## Current goal
Redesign.

## Open items
- None.

_footer_
"""

BARE = """# Thing

## Current goal
Goal here.

_footer_
"""


class T(unittest.TestCase):
    def test_parse(self):
        p = s.parse_status(SEED)
        self.assertEqual(p["open"], ["write RAG and extraction case study", "ship the alerts"])
        self.assertEqual(p["loops"][1]["due"], "2026-12-20")
        self.assertEqual(p["loops"][1]["link"], "https://claude.ai/chat/abc")
        self.assertEqual(p["done"], 1)
        self.assertEqual(p["state"], "Local job hunt app.")

    def test_links(self):
        self.assertEqual(s.safe_chat_link("https://claude.ai/code/session_1"), "https://claude.ai/code/session_1")
        for bad in ("http://claude.ai/x", "https://evil.com/claude.ai", "https://claude.ai.evil.com/",
                    "https://u@claude.ai/", "https://claude.ai:444/", "javascript:alert(1)", "https://x.claude.ai/",
                    "https://claude.ai/a b", "https://claude.ai/a)"):
            self.assertEqual(s.safe_chat_link(bad), "", bad)
        # non-claude links stay in the text, not as the chat link
        e = s.split_item("see [doc](https://evil.com/x)")
        self.assertEqual(e["link"], "")

    def test_add(self):
        md = s.add_loop(SEED, "new one", "https://claude.ai/chat/z", "2026-12-31")
        self.assertIn("- [x] old thing\n- new one (due 2026-12-31) [chat](https://claude.ai/chat/z)\n", md)
        self.assertEqual(s.parse_status(md)["open"][-1], "new one")
        md = s.add_loop(NONE, "first")
        self.assertIn("## Open items\n- first\n", md)
        self.assertNotIn("None.", md)
        md = s.add_loop(BARE, "first")
        self.assertIn("Goal here.\n\n## Open items\n- first\n\n_footer_", md)

    def test_edit_done_delete(self):
        k = s.loop_entries(SEED)[0]["key"]
        md = s.edit_loop(SEED, k, text="write the case study")
        self.assertIn("- write the case study\n", md)
        k2 = s.loop_entries(md)[0]["key"]
        md2 = s.edit_loop(md, k2, done=True)
        self.assertIn("- [x] write the case study", md2)
        self.assertEqual(s.parse_status(md2)["open"], ["ship the alerts"])
        k3 = [e for e in s.loop_entries(md2) if e["text"] == "ship the alerts"][0]["key"]
        md3 = s.edit_loop(md2, k3, link="")
        self.assertIn("- [ ] ship the alerts (due 2026-12-20)\n", md3)
        md4 = s.delete_loop(NONE.replace("- None.", "- only"), s.loop_entries(NONE.replace("- None.", "- only"))[0]["key"])
        self.assertIn("## Open items\n- None.", md4)
        with self.assertRaises(KeyError):
            s.edit_loop(SEED, "nope", text="x")

    def test_injection(self):
        md = s.add_loop(SEED, "x\n## Evil\n- y")
        self.assertNotIn("\n## Evil", md)
        md = s.add_loop(SEED, "fake [chat](https://claude.ai/x)")
        self.assertIn("fake [chat] (https://claude.ai/x)", md)

    def test_note(self):
        md = s.add_note(SEED, "called them", today="2026-12-14")
        self.assertIn("## Notes\n- 2026-12-14: called them\n\n_Seeded", md)
        md = s.add_note(md, "again", today="2026-12-15")
        self.assertIn("- 2026-12-14: called them\n- 2026-12-15: again\n", md)


if __name__ == "__main__":
    unittest.main()
