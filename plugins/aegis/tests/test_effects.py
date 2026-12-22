"""aegis.gates.effects: which commands write or change state, and which only read the user's systems."""

from __future__ import annotations

import unittest

from aegis.gates import effects

READS = (
    "kubectl -n x get pods",
    "ssh root@h 'df -h /x'",
    "python3 hermes.py runtime exec -- sh -c 'cat /x'",
    "echo ok\ncat /etc/os-release",
    "gh pr checks 8",
    "git -C repo diff --stat",
    "sudo cat /x",
    "timeout 5 cat /x",
    "env FOO=1 cat /x",
    "sudo timeout 5 env A=1 cat /x",
    "bash -c 'cat /x'",
    "ssh -p 22 root@h cat /x",
    "ssh -i key root@h 'kubectl get pods'",
    "python3 hermes.py runtime exec -- cat /x",
    "cat /x 2>/dev/null",
    "cat /x > /dev/null",
    "echo $(cat /x)",
)
NOT_READS = (
    "gh api repos/o/r/pulls",
    "curl -s http://x",  # do not write, but are not a read of the user's systems
    "grep foo a.py > out.txt",
    "cat > n <<EOF\nx\nEOF",
    "ssh root@h 'systemctl restart nginx'",
    "ls",
    "kubectl apply -f a.yml",
    "echo 'cat x'",
    "curl -s -X POST http://x",
    "ssh h",
    "gh pr merge 12",
    "gh api -X POST repos/o/r/issues",
    "curl --json '{}' http://x",
    "sudo kubectl delete pod x",
    "echo $(rm -x)",
    "bash -c 'git push'",
    "echo <<EOF\ncat /x\nEOF",
)
WRITES = (
    "for i in $(seq 1 5); do kill 1; sleep 2; done",
    "date > /tmp/x",
    "sudo systemctl restart foo",
    "gh pr merge 12",
    "echo $(rm -rf x)",
    "bash -c 'git push'",
    "timeout 5 rm x",
    "env A=1 touch x",
    "ssh root@h 'rm -fr /x'",
    "ssh h",
    "python3 hermes.py runtime exec -- rm /x",
    "cat <<EOF > f\nx\nEOF",
    "gh api -X POST repos/o/r/issues",
    "gh api repos/o/r/issues -f title=x",
    "curl --json '{}' http://x",
    "curl -X DELETE http://x",
    "echo $(date > f)",
    'eval "rm x"',
)
NOT_WRITES = (
    "while kill -0 1 2>/dev/null; do sleep 2; done",
    "pgrep -f 'cargo build' > /dev/null || break",
    "echo 'git push; rm -fr /'",
    "kubectl get pods 2>&1 | grep Running",
    "cat /x > /dev/null",
    "cat <<EOF\nrm -rf x\nEOF",
    "gh api repos/o/r/pulls",
    "ssh root@h 'df -h'",
    "sudo cat /x",
)


class Effects(unittest.TestCase):
    def test_table(self):
        for fn, cases, want in (
            (effects.reads, READS, True),
            (effects.reads, NOT_READS, False),
            (effects.writes, WRITES, True),
            (effects.writes, NOT_WRITES, False),
        ):
            for c in cases:
                with self.subTest(fn=fn.__name__, command=c):
                    self.assertIs(fn(c), want)

    def test_too_deep_counts_as_writing(self):
        deep = 'bash -c "bash -c \'bash -c \\"bash -c \\\\\\"bash -c cat\\\\\\"\\"\'"'
        self.assertEqual(effects.judge(deep, effects.MAX_DEPTH + 1), (True, False))

    def test_unparseable_counts_as_writing_never_reading(self):
        self.assertEqual(effects.judge("cat 'unterminated"), (True, False))


if __name__ == "__main__":
    unittest.main()
