# Agent engines and connections

Draft for owner review. Pocket Game Studio owns game context and tools. Constellation Instance owns its supported agent selection and service boundary. The selected engine owns its conversation execution and provider capabilities. Integration owners qualify each connection.

## Promises

1. The handheld can run the studio, tool execution, project storage, builds and playtesting without a nearby computer. Cloud inference, subscription capabilities and transcription retain their declared internet dependencies. Installed games and their saves remain usable offline. Offline creator input is retained with a clear waiting or unavailable state.
2. Provider and account configuration is available from the experience. Models offered for a new selection come from discovery for the actual selected account and route. The saved model appears as In use. Failed or empty discovery shows Retry. Refresh never changes a configured model or an active conversation implicitly.
3. The official Codex app-server path uses Codex-managed sign-in and the shared adapter for thread/turn execution, host tools and artifact receipts. The alternate Constellation Runtime/provider path uses its supported authentication and capabilities. The experience chooses a route explicitly and records that binding. Changing route does not claim to resume an incompatible engine thread.
4. Hosted image generation is optional. When the selected route supports it, the agent can generate, inspect, revise and save the original output within its work. Original bytes and bounded inspection previews have distinct identities. A missing capability receives an honest fallback, such as procedural art or an explicitly configured generator. Another paid account or API key requires owner selection.
5. Thread resumption validates the effective account/workspace and saved operation state. Account changes cannot send retained private context to a different identity silently. A completed host effect or image edit is reconciled before replay. Cancellation and interrupted receipts preserve useful completed artifacts.
6. Slack, Companion and the handheld address the same project library and work identities when connected. A reply names the relevant game and version. Concurrent requests preserve project selection and ownership. Remote access authenticates its caller and conveys the caller's permitted authority. Network changes do not require a development computer to relay normal operation.
7. Generic engine execution, account binding, cancellation, host-tool dispatch and original-byte artifact handling belong at shared Constellation/adapter boundaries when other consumers can rely on them. Pocket Game Studio retains game context, engine SDK integration, device resource policy, playtesting, saves and game presentation. Upstream adoption requires qualification by its owning project.

## Check

Disconnect the development computer and create, revise, test and play through regular handheld chat. Resume a saved operation after a network break. Switch workspace mid-turn and interrupt after artwork completes before its receipt saves. Verify the same original bytes reload and completed edits are accounted for. Exercise live model discovery failure, a route with no artwork capability, and feedback from Companion while the selected game is running.

## Left open

Provider parity follows actual capabilities and per-route evidence. Cross-device replication of an entire project or engine conversation is a separate proposed feature. The shared protocol and package versions are deployment facts recorded with tests, rather than perpetual version pins in this contract.
