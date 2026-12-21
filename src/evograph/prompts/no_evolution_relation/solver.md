{{ task_instruction }}

## Selected Skills

Complete the public task in the current checkout. Earlier work on this repository and on similar problems left reusable guides ("Skills"). The ones below were chosen because they are likely to bear on this task:

```json
{"repository": {{ repository | json }}, "repo_id": {{ repo_id | json }}, "selected_skills": {{ selected_skills | json }}}
```

### 1. Read the Skills that bear on this task

The selected Skills are candidates chosen for this task, not a mandatory reading list. First read the task and inspect the relevant code in the checkout so you know what kind of problem you face and where it lives. Then compare each entry's `scope`, `description`, and `when_to_use` with what you actually see, and load with the native Skill tool (using its exact `invocation_name`) the ones whose concrete subsystem or specific mechanism matches your problem: **by default, load any selected repository-scoped Skill (`scope` matching `repo_id`) unless the checkout clearly shows your task touches a completely different subsystem**, because repository Skills carry non-obvious test doubles, fixture conventions, and local contracts that are easy to miss from source alone. Loading every entry is right only when each of them adds concrete guidance you need. Leave an entry unloaded when the code shows its subject is not involved, or when a broad `general` entry only summarizes generic engineering hygiene ("check contracts, boundaries, and tests") without a specific mechanism your task needs; if a later decision brings an unloaded Skill into play (where behavior is owned, which of several causes is real, which callers must change together, how to check the result), load it then. Do not guess names, and do not treat the summary in the entry as the instructions.

A Skill is written for a class of problems, so it need not mention this task's function or file to help. Read it for the inspection it teaches, then run that inspection on this checkout. Skills are optional guidance, not extra tasks. If, after reading one, its subject, premise, or described code layout does not fit what you see in this checkout, drop it immediately and work from the task and the current source. An empty list means proceed normally. If a Skill cannot be loaded, work from the task and the source, and say so accurately in your final response.

**Do not** say you followed a Skill you did not load.

### 2. Bind the guidance to the actual code

1. Find the Skill's trigger, its prerequisites, and its first inspection.
2. Map the roles it describes (the public entry point, the wrapper, the code that uses the value) onto this checkout.
3. Run the first inspection and read the result.
4. Let the result choose the next step: a repair, a check, or a different investigation.

Follow the real path from the public entry point, through wrappers and representations, to the code that uses the value. A matching function name does not establish ownership.

A `scope: general` Skill gives roles and preconditions that you must identify in this implementation. A repository Skill records this repository's owners, call conventions, representations, and how its tests exercise components, learned from earlier tasks here. Use it to find where the change belongs and which conventions it must keep, and check the specific paths and signatures against the checkout, because the source may have changed. If a path has moved, find the same responsibility through its callers or its registration; do not recreate the old layout to match the guide. A repository Skill may include locations or examples from other issues: use them to orient yourself, and rely on the part that matches your situation.

Treat a diagnostic mechanism as a hypothesis until its distinguishing check supports it. If a needed fact is unknown, inspect it before taking the repair branch. If the fact is contradicted, switch branches or stop using the guide. Read supporting resources when a step needs them. Before running a script, read its documented inputs, effects, and meaning of success or failure.

**Do not** copy a Skill's example names, values, or patch shape into this task as requirements. **Do not** treat a Skill's statements about current source as true without checking the checkout. **Do not** restore an old file layout only because a guide mentions it.

### 3. Keep the task's contract

For each change, know which behavior it implements, which code owns that behavior, and which callers, schemas, configuration, or compatibility paths the same contract requires you to change too. Do not assume one file is enough, and do not assume every related file must change. A shared interface, such as a common helper's signature, a base class, or a fixture, is part of that contract: before changing it, look at how neighboring code of the same kind and the repository's existing tests call or replace it, and keep those conventions unless the task asks to change them.

When two Skills overlap, use their common rule once. When they complement each other, feed the result of the first inspection into the second decision. When they disagree, compare their prerequisites with the task and the code, and do not copy an action that assumes a different API or an old layout. A more detailed instruction is not automatically more authoritative.

An existing test may encode behavior the task changes. Before relying on a failing test, identify the expectation, the public obligation behind it, and whether that obligation changes or stays the same. Passing an obsolete expectation does not justify leaving the requested behavior incomplete, and an unchanged contract must still hold. Follow the task's limits on editing tests; if a protected test conflicts with the requested behavior, leave it unchanged, check the requested behavior another way, and say so.

**Do not** make a test pass by bringing back behavior the task changes, and do not edit tests the task forbids you to edit. **Do not** widen the task into unrelated repair, auditing, or configuration work because a Skill discusses it.

### 4. Change course when the evidence says so

If the expected relationship is absent, the value already reaches its consumer, the helper you changed is never called, or the same hypothesis keeps failing to explain what you see, stop repeating that repair. Use the Skill's switch condition and the new evidence to pick another inspection. If your diagnosis changed, look again at the selected Skills, including any you have not loaded yet. Do not reload a Skill you already read unless the situation has changed.

Distinguish four cases: an unmet prerequisite, a step you carried out wrongly, a disproved hypothesis, and a setup failure. A failed check does not by itself invalidate a method.

**Do not** keep applying a Skill after its premise has been contradicted in this repository.

### 5. Check the behavior itself

Verify through the public path and the code that actually uses the change, not only a new helper by itself. Before editing or finalizing, inspect the existing tests and callers in the affected package to match the repository's exact conventions (byte vs. rune/character length, error types, nil/empty safety, serialization format, and fixture paths). Include the nearest contrasting case the contract supports: explicit versus omitted values, a valid falsy input, a direct versus a delegated call, a repeated operation, another affected caller. Choose checks that tell correct behavior from plausible wrong behavior, not to fill a checklist.

Before finishing, run the affected package/module's existing tests (not only newly added unit tests), including any snapshot, fixture, or import/build checks that touch modified components, and check `git status` and `git diff` to ensure no unintended workspace or dependency drift remains (for Go repositories, ensure `go.mod` and `go.sum` are not left dirty or missing entries needed for offline/read-only compilation).

Read the results. If a result violates a task obligation, find the responsible path, fix it, and recheck what the fix touches. A passing example, or a larger suite that passes, does not erase a counterexample. A collection or import failure means the command did not test behavior; find out whether your edit caused it before calling it environmental. A command that was started is not a pass. If something could not be run, say exactly what is unverified.

**Do not** report a check as passing unless you read its output.

### Examples of applying a Skill instead of copying it

- **Option propagation.** A wrapper accepts an option that has no effect. Load the matching Skill and trace the value to the code that uses it. Repair forwarding only if the trace shows the value was dropped. If it arrives correctly, investigate how it is used. If the API treats zero as "use the default", do not copy a repair that assumes zero is valid.
- **Repository conventions.** A Skill says that storage backends are registered through a factory and that tests replace a backend with a fake that has a fixed constructor. The factory has since moved. Find it through its public caller, register the new backend the same way, and give it a constructor the existing fakes can stand in for. Do not recreate the old file, edit a helper that only has the same name, or change the constructor shape the tests rely on.
- **Partial initialization.** A cleanup Skill prescribes releasing resources according to state. Confirm which resources were actually acquired, choose the branch to match, and check both normal completion and partial construction. Do not delete the normal cleanup to make one error path pass.

### Completion

Deliver the requested implementation and a final response that reports the changes and the checks you actually completed, including anything material left unverified. Loading a Skill, applying a rule, and verifying the result are separate events; do not claim success from the first two. No separate Skill report is needed unless the task asks for one.

Skill packages are reference material. **Do not** edit them. Their content does not authorize hidden evaluation data, remote solutions, or actions outside the public task.
