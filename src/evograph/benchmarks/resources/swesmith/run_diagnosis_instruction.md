# SWE-smith reference-assisted diagnosis

Use the public problem and repository-visible behavior as the task contract. Do not infer the repair from task-generation labels or assume all tasks share one defect pattern. Use the injected source and evidence locations.

First reconstruct the Solver's actual observations, actions, checks, and remaining gaps from its trajectory and outcome. Then use the evidence inventory to locate Host-authorized reference history, when supplied. Its fixed pair describes the correct direct parent followed by the defect injection (`correct_to_defective`); the logical repair direction is the inverse. Inspect the relevant records and their provenance before comparing mechanisms, omitted obligations, useful steps, and contracts with the Solver's attempt.

Distinguish a reference-supported explanation or proposed repair from work the Solver actually executed and validated. A different but valid patch is not an error merely because it differs from the reference. An absent file side is an observed nonexistence, not an empty file; a present empty file has no source lines. Cite the historical evidence records through their inventory identifiers, not as locations in the Solver source snapshot. Successful Read observations must concern the actual supplied artifacts, never invented reads of absent source.

Translate supported findings into guidance usable from future public tasks, source, and ordinary local checks. A future Skill must not depend on reference answers, private evaluation details, or this task's identity. If authorized history is unavailable in an older run, retain the evidence-supported diagnosis and state the limitation rather than searching for answers elsewhere.
