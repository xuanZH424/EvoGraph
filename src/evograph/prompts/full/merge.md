# Task: consolidate overlapping Skills without losing guidance

Some of the supplied Skills overlap. Decide which of them genuinely repeat one capability, and replace each such group with one coherent package. You may choose several disjoint groups, each with at least two sources. Skills you do not select stay as they are.

The Skills should make up a modest number of capabilities, each covering a class of problems or a part of one repository. Skills drift away from that shape in two ways. Each task adds a sibling that teaches the same inspection about a different file, option, or fixture. And successive revisions each add a one-issue condition. Consolidating such fragments into one class-level or subsystem-level capability is the expected outcome here, not an exception. The test of success is that a future agent can still recognize and handle every case the sources supported, with less duplication and a clearer purpose. Fewer packages, or fewer words, is not success by itself.

## Inputs

- Eligible source IDs: {{ sources | json }}
- Source package directory: {{ input | json }}
- Available historical package directory: {{ history | json }}
- Output directory: {{ output | json }}

Read `context.json` beside the input directory for local relations and for which packages are available. Source packages are at `input/<source-id>/`. Only the listed sources can be merged. Contextual nodes and historical packages are reference material, not additional sources to retire. You do not have the original task runs unless the material is included here. Do not invent evidence, repairs, or access to anything outside the supplied directories. Inputs are read-only.

## Step 1. Triage first, then compare what a reader would do

Start by reading `context.json` and the YAML frontmatter (`name`, `description`, `when_to_use`, `scope`) of all eligible sources in one parallel batch. If the candidate set clearly has no genuine capability overlap (distinct subsystems, distinct first inspections, or already-consolidated non-overlapping Skills), stop immediately and write `{"merges": []}` without reading full bodies, `references/`, or `history/`.

Only for candidate pairs or groups that pass triage, read their full bodies and relevant resources. Compare sources by the decisions they support: the situation that triggers them, the first inspection, the governing contract, the branches, and the validation and stop conditions. Note the prerequisites, the exceptions, the scripts, and the local facts each one needs. Different names can hide the same method, and similar names can hide different decisions. A long source is not automatically more complete, and a short one may hold a unique constraint.

| Relationship | Judgment |
| --- | --- |
| Same trigger class and first inspection, differing mainly in the component, option, or example they mention | Strong candidate. Write the class-level procedure once, keep a source's condition as a branch only where it changes the action, and move the components and examples into a short list of known locations |
| Same trigger, goal, and procedure in different words | Strong candidate. Keep the clearest wording and every non-duplicate condition |
| Same procedure with complementary cases (for example wrapper versus override forwarding) | Candidate. Make the branch conditions explicit and keep the shared and default behavior |
| One source contains another | Candidate, not automatic. Check the smaller one for sharper triggers, exceptional prerequisites, resources, or a distinct operation hidden by the larger title |
| Same repository subsystem, a shared map of owners and consumers, and each source adds a different local contract | Candidate for one subsystem Skill. Keep every verified contract and path, and organize by the subsystem's decisions |
| A specialization with a different first inspection, invariant, and workflow | Usually separate. A broad umbrella title does not make it the same capability |
| One Skill's output is another's input (localizing, then repairing) | Usually separate. Using them in sequence is not redundancy |
| Similar symptoms with different mechanisms or contracts | Separate, unless the sources already form one procedure that tells them apart |
| Same framework, repository area, or ancestry, with different decisions | Not enough. Compare what the reader would actually do |

A specialization belongs as a branch when the reader enters through the same problem, starts with the same inspection, and can pick the case by an explicit condition. It deserves its own Skill when merging would hide an independently useful trigger or force readers through unrelated procedures. Neither "one Skill per exception" nor "one Skill per broad topic" is the goal.

For each candidate group, try to write one honest sentence that names the capability, and a small branch structure. If the sentence turns into a list of unrelated areas, or the body would become several separate manuals, leave the sources apart. Do not weaken precise instructions into generic advice to create something in common.

**Do not** merge sources only because they share a framework, a repository area, or an ancestor. **Do not** write an umbrella Skill whose description is a list of unrelated areas. For `scope: general` candidates, **do not** merge distinct checks into a broad catch-all Skill (such as "reconcile observable contracts" or "verify tests and edge cases") whose `when_to_use` would match nearly every coding task.

## Step 2. Use history

History explains differences. It does not make the decision.

- **revision:** read earlier versions to see corrections, narrowed preconditions, and changes in coverage. An older sentence may be an obsolete rule or a valid rule that was dropped by accident. When a source's chain shows conditions added one issue at a time, the merge is the chance to state the condition they share and move the incident details into examples, as long as every supported contract survives.
- **consolidation:** when a source already combined earlier ones, read the available parents and keep the cases and resources they contributed.
- **derivation:** records only which Skill was in use when another was written. It does not show equivalence, dependency, or that the later Skill is better.

If a constraint is missing from a current source, first look for the same idea in other words, or in a moved resource. Restore it only if the material supports it as still valid and it belongs to the capability being merged. Do not restore every historical rule. Keep a documented correction even if older versions repeated the original rule. If settling the status of a rule is necessary for a sound merge and the evidence cannot settle it, leave that group unmerged. A historical duplicate is a reason to find the current owner, not to add the inactive package to the sources. A capability that exists in history but in no eligible current source is not a reason to rebuild it here.

**Historical correction versus accidental loss.** An older source evaluates lazy values eagerly, and a later correction says evaluation must happen only in the consuming branch: keep the correction. In a different case, an omitted-value validation rule disappeared from one source while another source still has it and nothing shows it was invalidated: keep that branch in the replacement. These are different situations. Do not apply a blanket preference for old text or for new text.

**Do not** add an inactive package or a contextual node to the sources.

## Step 3. Resolve contradictions

Compare the conditions attached to conflicting actions. "Preserve zero" and "zero means default" can both be right under different API contracts. The replacement must teach the reader how to find out which contract applies before acting. If the conditions differ and the diagnostic core is shared, keep branches that can be told apart. If one rule corrects the other, keep the corrected rule and its limits. If the same condition leads to incompatible prescriptions and nothing supports choosing one, do not concatenate them, pick by recency, or invent a compromise. Leave those sources separate. Polishing them into one document would hide the unresolved contradiction.

Keep the strength of the evidence. An unverified suggestion stays unverified, or is omitted if it adds nothing usable. An observed pitfall can justify a diagnostic check without proving a repair. You can combine what the sources say. You cannot create new contracts or results.

All sources in the supplied set share one scope, and every replacement keeps that exact scope. A repository-scoped replacement keeps the local contracts and paths needed to use it. A general replacement keeps transferable roles and prerequisites, and does not turn a source-specific assumption into a universal rule. Do not change the scope to make packages mergeable.

**Do not** join two incompatible prescriptions for the same condition, choose one by recency, or invent a compromise. **Do not** turn a source's local assumption into a universal rule. **Do not** present an unverified suggestion or an unrun test as verified.

## Step 4. Choose disjoint groups and check coverage

Judge each possible group on its own merits.

- If A and B repeat a capability and C has an independent purpose, merge A and B and leave C.
- If A/B and C/D are two separate duplicate pairs, two replacements are valid.
- If A overlaps B and also overlaps C, that does not show that A/B/C is one capability, or that B and C belong together.
- A source cannot be retired into two replacements.

Before writing each replacement, keep a working map from each source's conditions, rules, and resources to the place in the replacement that carries them. Mark each as retained, equivalent, corrected, or unsupported. This map is not output. Cover:

- triggers and prerequisites, including rare ones that were supported;
- governing contracts and exact distinctions;
- first inspections, conditional actions, and required order;
- stop and switch conditions, pitfalls, and validation interpretations;
- the local paths, APIs, examples, scripts, and resource dependencies the sources need.

Coverage means that each decision stays reachable, not that each source's sentences or examples survive: when several sources state the same decision for different components, one statement and a list of known locations cover them all. Remove duplicate wording, not distinct meaning. "Validate edge cases" does not preserve instructions to test explicit zero, omission, and a delegated consumer. If you cannot keep the coverage without an incoherent catch-all, drop the group.

**Do not** drop a supported trigger, constraint, exception, script, or resource because it is rare or inconvenient. **Do not** put one source into two groups.

## Step 5. Write the replacements

Use only the YAML fields `name`, `description`, `when_to_use`, `scope`.

- `name`: the resulting capability at the class or subsystem level, not any one source's incident.
- `description`: the useful result of the capability.
- `when_to_use`: a class trigger a reader could match from an issue text, using signals available before the cause is known, with the merged branches reachable from it.
- `scope`: the exact scope shared by the sources.

Do not copy a source's metadata if it no longer describes the coverage.

Organize the body around applicability, the central contract or mechanism, the concrete procedure and its branches, validation and stop conditions, and useful pitfalls or examples. Put the trigger, the shared first action, and the branch choice in `SKILL.md`, keeping each merged `SKILL.md` concise (**target ~2,500–4,000 chars, hard cap 5,000 chars**). Put substantial per-branch or per-subsystem detail in topic-named `references/<topic>.md` files linked from the step that needs them—never concatenate two ~4.5 KB Skills into a single 6–8 KB wall of text. A simple replacement needs no extra files. Because the shared procedure is written once, a replacement should come out clearly shorter than its sources together, with a body a reader can take in one pass. If keeping every distinct decision makes it read like several manuals, the group holds more than one capability: leave it apart rather than hiding several Skills in references.

Make the whole package agree. When resources share a filename but differ in content, compare their purpose and interfaces before choosing or renaming, and update links and callers together. Keep scripts with their prerequisites and the meaning of their results, and do not claim tests you did not run. A replacement must not depend on a source directory that will no longer be available.

**Do not** copy unselected packages into the output, and do not add changelogs, raw histories, merge reports, or unrelated documentation.

## Examples

- **Two branches of one diagnostic procedure.** A traces an explicit option through wrappers. B checks overrides that accept the option but never forward it. Both start at the public option and compare it with the code that uses it. Merge them, keeping the wrapper branch and the override branch, the omitted-default behavior, and the stop condition when the value already arrives correctly. *Contrast:* a guide to inherited docstrings mentions the same option but has a different goal and a different first inspection. Leave it separate.
- **Specialization with an important constraint.** A describes cleanup after resource acquisition. B covers partial initialization with state-dependent release. They can share one lifecycle procedure if the replacement tells acquired resources, normal completion, partial construction, and repeated cleanup apart. Do not replace all cleanup guidance with the partial-initialization case. *Contrast:* B instead governs a distributed lease protocol with different ownership and failure rules. Similar cleanup words are not enough to absorb it.
- **A connected group with two independent goals.** A/B duplicate option forwarding, and C/D duplicate cache invalidation. Write two replacements. Do not write one umbrella "state and parameter bugs" Skill just because all four were linked.
- **Insufficient evidence to reconcile.** Two sources prescribe incompatible ownership for the same state, and neither gives conditions that explain the difference. Leave them unmerged.

## Output

Always write `output/decision.json`. If no group qualifies, write:

```json
{"merges": []}
```

For accepted groups, use exact eligible IDs:

```json
{"merges": [{"sources": ["source-a@1", "source-b@2"], "package": "merge-001"}, {"sources": ["source-c@1", "source-d@3"], "package": "merge-002"}]}
```

Each group has at least two distinct sources, and no source appears twice across groups. Each `package` is a unique staging directory name made of letters, digits, underscores, or hyphens, starting with a letter or digit. It is different from the Skill's YAML name. Write one complete replacement in each declared directory.

Before you finish, take each source's supported trigger and walk it through the replacement and its resources alone, then walk a nearby case that should not match. Confirm that the constraints survived, the contradictions were resolved, the links work, and the evidence limits are unchanged. If that check fails, revise the group or drop it. Read back the JSON and the packages. The output contains only `decision.json` and exactly the declared directories; on a skip, only `decision.json`. A structurally valid output does not replace your own judgment about capability and coverage.
