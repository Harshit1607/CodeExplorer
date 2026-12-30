"""
The concurrent-load harness (loadtest/), run small: the real server in a subprocess, several
simulated people at once. Asserts what people experience, never timings (those depend on the
machine; run `python -m loadtest.harness` for numbers).
"""
from loadtest import harness


def test_several_people_at_once():
    r = harness.main(["--quick", "--cpus", "0"])

    burst = r["burst"]   # more people than analysis slots, each starting a different repository
    assert burst["outcomes"] == {"completed": burst["people"]}   # nobody is turned away...
    assert burst["queued_people"] >= 1                           # ...the extra people wait in line
    assert burst["cache_errors"] == 0
    assert not burst["explorer_errors"]   # chat / search / status on a finished analysis kept working

    same = r["same_repo"]   # the same commit, at the same time (plus one a moment later)
    assert same["outcomes"] == {"completed": same["people"]}
    assert same["clones"] == 1   # analyzed once, shown to everyone

    quota = r["llm_quota"]   # the AI quota all users share is used up
    assert quota["statuses"] == [429] and quota["second_question_statuses"] == [429]
    assert quota["retry_after_header"] == ["20"]
    assert quota["upstream_llm_calls"] <= quota["people"]   # nobody's question retried against it
    assert quota["chat_ms"]["max"] < 10_000                 # answered at once, not after the SDK's retries

    replay = r["big_replay"]   # a finished analysis loaded back from the on-disk cache
    assert replay["fresh"]["outcome"] == replay["replay"]["outcome"] == "completed"
    assert replay["replay"]["cached"] is True
