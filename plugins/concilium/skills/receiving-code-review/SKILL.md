---
name: receiving-code-review
description: Use when review findings arrive. Treat each one as a hypothesis until its file:line is checked.
---

# Receiving code review

A finding is a hypothesis until you have read its `file:line` and seen the claim hold there.

1. Read the cited lines before you agree or disagree. Check only the cited finding, not the whole
   diff again.
2. Evidence decides: a command and its output, or the line that shows it. Indirect evidence stays
   a hypothesis; an empty grep proves nothing.
3. Verdict per finding: confirmed, wrong (say why, with the line), or needs a decision. Do not
   thank, do not perform agreement, do not soften a finding to close it.
4. A finding on a leak or data loss is a gate: reproduce it, do not merge around it.
5. Applying a fix needs the user's decision unless they asked you to decide alone.
6. A fix that changes logic gets a new quick review aimed at what the code now accepts or refuses,
   beyond the case fixed.
7. A decision that settles a finding goes where the next reader looks (code comment, plan, decisions
   file), not only in the chat.
