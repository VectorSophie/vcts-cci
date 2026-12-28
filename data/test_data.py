import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import audit  # noqa: E402
import collect  # noqa: E402


class Data(unittest.TestCase):
    def test_region(self):
        old = "\n".join(f"line {i}" for i in range(1, 41))
        edit = lambda n: old.replace(f"line {n}\n", f"changed {n}\n")
        self.assertTrue(collect.region_changed(old, edit(20), 20, 20))
        self.assertTrue(collect.region_changed(old, edit(22), 20, 20))
        self.assertFalse(collect.region_changed(old, edit(30), 20, 20))
        self.assertTrue(collect.region_changed(old, old.replace("line 20\n", "line 20\nnew\n"), 20, 20))  # insertion
        self.assertFalse(collect.region_changed(old, "new\n" * 9 + old, 20, 20))  # lines only moved down

    def test_hunk_line(self):
        self.assertEqual(collect.hunk_line("@@ -1,3 +5,4 @@ f()\n a\n-b\n+c\n+d"), (7, "d"))
        self.assertEqual(collect.hunk_line("@@ -1,3 +5,4 @@\n a\n-b"), (None, "b"))
        self.assertEqual(collect.hunk_line("garbage"), (None, None))

    def test_scrub(self):
        self.assertEqual(collect.scrub("cc @some-one, x@y.org"), "cc @user, <email>")
        self.assertEqual(collect.scrub("add `@Override` and @types/node"), "add `@Override` and @types/node")

    def test_duplicates(self):
        a = {"comment": "this leaks the file handle on error", "hunk": "@@ -1 +1 @@\n+f = open(p)\n+data = f.read()\n+return parse(data)"}
        b = {"comment": "please rename this", "hunk": "@@ -1 +1 @@\n+int main(void) { return do_something_else(argc, argv); }"}
        self.assertEqual(audit.duplicates([a, b, dict(a)]), [(2, 0)])

    def test_funnel_rejects(self):
        good = {"ok": True, "created_at": "2020-01-01", "licence": "MIT", "hunk_matches": True, "fix": "x", "comment": "c" * 30, "repo": "a/b"}
        for bad in ({"bot": True}, {"negative": True}, {"created_at": "2023-01-01T00:00:00Z"}, {"licence": "GPL-3.0"}, {"licence": None},
                    {"self": True}, {"fix": None}, {"repo": "GetSentry/sentry"}):
            self.assertEqual(audit.funnel([good | bad])[1], [], bad)
        self.assertEqual(audit.funnel([good])[1], [good])


if __name__ == "__main__":
    unittest.main()
