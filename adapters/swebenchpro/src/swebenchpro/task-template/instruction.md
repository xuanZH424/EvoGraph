Implement the changes described below in the repository at /app, satisfying the provided requirements and interface specifications.

This is an unattended, non-interactive task. No person will respond to questions or approve a plan. You are authorized to inspect the repository, edit the source code, and run local checks. Proceed from investigation through implementation and verification in this session; do not stop after proposing a solution or ask whether to continue. Resolve ambiguity using the description, requirements, interfaces, and repository evidence, choosing the smallest compatible change and noting any material assumptions in your final summary.

<pr_description>
{problem_statement}

Requirements:
{requirements}

New interfaces introduced:
{interface}
</pr_description>

Work in /app and use the available tools to:
1. Locate the relevant implementation and read the surrounding code and existing tests. Keep exploration focused on the requested behavior and interfaces.
2. Reproduce the failure with a focused local check when feasible. For a feature request, identify a concrete check of the requested behavior.
3. Make the necessary source changes, following the repository's conventions and preserving unrelated behavior. Implement the fix in the files; a suggested patch in your final response is not the deliverable.
4. Run the reproduction and relevant available tests, inspect their output, and fix regressions caused by your changes. Check applicable edge cases and the specified interfaces. If a check cannot run, use other available evidence and report the exact blocker; do not claim that an unrun check passed.
5. Review the final working-tree diff and remove temporary debugging artifacts you created. Leave the source changes applied for evaluation.

Do not install or upgrade a large third-party runtime merely to validate a patch. Use the repository-provided environment. If a required dependency is absent, record that validation gap and switch to a bounded static or behavioral signal instead of waiting on an unbounded download.

Keep existing test files and grading infrastructure unchanged. You may use temporary standalone checks for validation. The evaluator manages its own tests; do not assume those tests are already present or have passed. Derive the fix from the supplied task and local code; do not retrieve an upstream solution, reference patch, or answer-bearing commit from the network or Git history. Local status and diff inspection are appropriate. Do not commit, push, or open a pull request.

Finish with a concise summary of the changes, checks actually run and their results, and any remaining limitations. If an external blocker prevents further progress, explain it and leave any valid partial fix applied rather than waiting for a reply.
