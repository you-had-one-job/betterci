#!/usr/bin/env python3
"""Tests for stacked-PR replay (-U0 --root patch-id) and retargeting before branch delete."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from mock_forge import MockForgeServer, git
from test_lander import clone_and_commit, make_repo


class TestReplay(unittest.TestCase):
    def test_stacked_pr_retargeted_before_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "low", {"low.txt": "1\n"}, "low", base="main")
            p_low = mrepo.create_pr("low", "main", "low")
            clone_and_commit(work, mrepo.bare_dir, "high", {"high.txt": "2\n"}, "high", base="low")
            p_high = mrepo.create_pr("high", "low", "high")

            repo.step()
            self.assertTrue(repo.step())  # merges low, retargets high -> main
            self.assertTrue(mrepo.prs[p_low["number"]]["merged"])
            self.assertEqual(mrepo.prs[p_high["number"]]["base"]["ref"], "main")
            self.assertIn((p_high["number"], "main"), mrepo.retargets)
            self.assertIsNone(mrepo.ref_sha("refs/heads/low"))

            repo.step()
            self.assertTrue(repo.step())  # merges high
            self.assertTrue(mrepo.prs[p_high["number"]]["merged"])

    def test_root_commit_sig_and_conflict_and_merge_commit_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            repo.fetch()
            main_sha = mrepo.ref_sha("refs/heads/main")
            # Root commit gets a real patch-id (--root), not EMPTY.
            sig = repo.commit_sig(main_sha)
            self.assertNotEqual(sig[2], "EMPTY")

            # Conflict detection
            clone_and_commit(work, mrepo.bare_dir, "a", {"same.txt": "a\n"}, "a", base="main")
            clone_and_commit(work, mrepo.bare_dir, "b", {"same.txt": "b\n"}, "b", base="main")
            repo.fetch(extra_branches={"a", "b"})
            new, files = repo.replay(mrepo.ref_sha("refs/heads/b"), mrepo.ref_sha("refs/heads/a"))
            self.assertIsNone(new)
            self.assertIn("same.txt", files)

            # A commit that differs from one on the base only in whitespace is a different change
            clone_and_commit(work, mrepo.bare_dir, "ws1", {"w.py": "if a:\n    b\n    c\n"}, "ws", base="main")
            clone_and_commit(work, mrepo.bare_dir, "ws2", {"w.py": "if a:\n    b\nc\n"}, "ws", base="main")
            repo.fetch(extra_branches={"ws1", "ws2"})
            new, files = repo.replay(mrepo.ref_sha("refs/heads/ws2"), mrepo.ref_sha("refs/heads/ws1"))
            self.assertNotEqual((new, files), (mrepo.ref_sha("refs/heads/ws1"), []))

            # Merge commit refused when base advances and replay is required
            git(work, "checkout", "-q", "-B", "mc", "origin/main")
            git(work, "merge", "-q", "--no-ff", "-m", "merge a", "origin/a")
            git(work, "push", "-q", "origin", "mc:refs/heads/mc")
            clone_and_commit(work, mrepo.bare_dir, "main", {"z.txt": "z\n"}, "advance main", base="main")
            repo.fetch(extra_branches={"mc"})
            new, why = repo.replay(mrepo.ref_sha("refs/heads/mc"), mrepo.ref_sha("refs/heads/main"))
            self.assertIsNone(new)
            self.assertIn("merge commit", why[0])

    def test_late_push_opens_followup_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp, delete_branch_after_merge=False)
            clone_and_commit(work, mrepo.bare_dir, "feat", {"f.txt": "1\n"}, "feat", base="main")
            pr = mrepo.create_pr("feat", "main", "feat")
            repo.step()
            self.assertTrue(repo.step())
            self.assertTrue(mrepo.prs[pr["number"]]["merged"])

            # Push a new commit to the already-merged branch
            clone_and_commit(work, mrepo.bare_dir, "feat", {"f2.txt": "2\n"}, "late commit")
            repo.step()
            open_prs = [p for p in mrepo.prs.values() if p["state"] == "open"]
            self.assertEqual(len(open_prs), 1)
            self.assertIn("late push after", open_prs[0]["title"])

    def test_preserve_commits_fast_forward_and_merge_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            # Case 1: base did not move -> pure fast-forward (new == head)
            h1 = clone_and_commit(work, mrepo.bare_dir, "ext1", {"ext1.txt": "1\n"}, "ext1", base="main")
            p1 = mrepo.create_pr("ext1", "main", "ext1", labels=("preserve-commits",))
            repo.fetch(extra_branches={"ext1"})
            new1, files1 = repo.merge_preserve(h1, mrepo.ref_sha("refs/heads/main"), p1)
            self.assertEqual(new1, h1)
            self.assertEqual(files1, [])

            # Case 2: base moved -> deterministic 2-parent merge commit M preserving H and fixup
            contrib_h = clone_and_commit(work, mrepo.bare_dir, "ext2", {"ext2.txt": "1\n"}, "contrib", base="main")
            fixup_h = clone_and_commit(work, mrepo.bare_dir, "ext2", {"fixup.txt": "2\n"}, "maintainer fixup")
            base_moved = clone_and_commit(work, mrepo.bare_dir, "main", {"m.txt": "m\n"}, "main moved", base="main")
            p2 = mrepo.create_pr("ext2", "main", "ext2", labels=("preserve-commits",))
            repo.fetch(extra_branches={"ext2"})
            m_a, files_a = repo.merge_preserve(fixup_h, base_moved, p2)
            m_b, files_b = repo.merge_preserve(fixup_h, base_moved, p2)
            self.assertEqual(files_a, [])
            self.assertEqual(files_b, [])
            # Deterministic across repeated calls (stateless restart safety)
            self.assertEqual(m_a, m_b)
            parents = repo.git("show", "-s", "--format=%P", m_a).split()
            self.assertEqual(parents, [base_moved, fixup_h])
            self.assertTrue(repo.is_ancestor(contrib_h, m_a))
            self.assertTrue(repo.is_ancestor(fixup_h, m_a))

            # Linear PR #2 queued behind M replays only PR #2's single-parent commits onto M
            p3_h = clone_and_commit(work, mrepo.bare_dir, "lin3", {"lin3.txt": "3\n"}, "lin3", base="main")
            repo.fetch(extra_branches={"lin3"})
            r3, files3 = repo.replay(p3_h, m_a)
            self.assertIsNotNone(r3)
            self.assertEqual(files3, [])
            self.assertEqual(repo.git("show", "-s", "--format=%P", r3).split(), [m_a])

            # Conflict on 2-parent merge reports exact conflicting files
            git(work, "checkout", "-q", "-B", "conf", contrib_h)
            with open(os.path.join(work, "m.txt"), "w", encoding="utf-8") as f:
                f.write("clash\n")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "clash")
            git(work, "push", "-q", "origin", "conf:refs/heads/conf")
            conf_h = git(work, "rev-parse", "HEAD")
            repo.fetch(extra_branches={"conf"})
            m_c, files_c = repo.merge_preserve(conf_h, base_moved, {"number": 9, "title": "clash"})
            self.assertIsNone(m_c)
            self.assertIn("m.txt", files_c)


if __name__ == "__main__":
    unittest.main()
