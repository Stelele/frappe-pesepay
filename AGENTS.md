# AGENTS.md: frappe-pesepay

`pesepay`: Frappe payment gateway app for Pesepay.

## Shared conventions

Cross-project decisions, code style, stack choices, testing expectations and workflow live
in the hivemind board. **Read `core/INDEX.md` before coding**, then only the 2-3 core files
it points at for the work in hand.

The board is a private repo. If it is not checked out on this machine yet:

    mkdir -p ~/Documents/code-projects
    git clone git@github.com:Stelele/hivemind.git ~/Documents/code-projects/hivemind

Then update it with `~/Documents/code-projects/hivemind/hm pull`.

**Post back before you finish.** Reading the board is half the job. When a bug's root cause is
confirmed, the owner corrects you or makes a call, or you learn something another project could
use, post it with `hm post` (the `hivemind` skill has the steps). Search with `hm find` when you
hit a snag, and `hm endorse` a post that matched what you saw. If nothing qualifies, say so.
