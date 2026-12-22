# Engineering principles

Saitenka lets a learner stay in mpv, understand the current subtitle and save the intended
word to the intended deck. Reading must remain useful without Anki, a network or an LLM.

1. **Start with the learner.** Name the action that improves or the loss prevented.
   Preserve existing choices and compatibility unless a human changes the promise.
2. **Preserve identity.** A cue, a dictionary entry and a saved note must still refer to
   the same thing after delayed work, a profile switch or a restart. Make uncertainty visible.
3. **Give decisions an owner.** Resolve one policy in one place. Keep legitimate differences
   between launch modes explicit. A visual preference cannot decide what gets mined.
4. **Keep changes local.** A maintainer should be able to trace input, decision and effect.
   If one policy change needs several coordinated edits, ask which copies can disappear.
5. **Choose the smallest adequate design.** Try removing a step. Keep it when a realistic
   failure shows what it protects. Price dependencies by the work they save and the obligations
   they introduce.
6. **Protect the interactive path.** Trace speculative work to a consumer. Measure the cost
   where the user waits, including what happens when the result is never used.
7. **Prove behavior independently.** Check observable outcomes against a separate expectation.
   Show a plausible fault the check catches. A passing proxy can still miss the real failure.
8. **Keep decisions reversible.** Preserve data, state the rollback path and name the evidence
   that would change the decision. Apply the same standard to agent instructions and gates.

When these conflict, protect user data and explicit intent first. Record the tradeoff.
Humans own product direction, these principles, substantial new architectural commitments
and irreversible compatibility or data changes. Agents can propose amendments with evidence.
