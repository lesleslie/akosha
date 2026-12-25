"""Guard: the SessionEnd merge trigger merges but does not push.

The trigger in ``mahavishnu.core.merge_hook`` fires unattended, on every
way a session ends; this repo's ``.claude/hooks/agent-merge-on-end.py``
is a thin adapter that pipes the host payload through it. Pushing to
``origin`` from that path is outward-facing and hard to reverse, so the
trigger invokes the pipeline with ``--no-push`` and the push stays the
operator's step.

The other fleet repos carry near-identical adapters and a test for each;
this one pins the shared trigger that fires here.
"""

from __future__ import annotations

from mahavishnu.core import merge_hook


def test_invoke_argv_passes_no_push() -> None:
    """The trigger's argv carries ``--no-push``.

    Dropping the flag puts the push back on the unattended path, so
    this test fails if it is removed.
    """
    argv = merge_hook._build_invoke_argv("/tmp/does-not-matter")

    assert "--no-push" in argv
    assert "mahavishnu.core.merge_to_main" in argv


def test_invoke_argv_carries_no_force_flags() -> None:
    """No force-push flag may ever appear in the trigger's argv.

    Belt-and-braces beside the decision doc's rule 2: the push command
    is a hard-coded string with no flags.
    """
    argv = merge_hook._build_invoke_argv("/tmp/does-not-matter")

    assert "--force" not in argv
    assert "--force-with-lease" not in argv
    assert "-f" not in argv
