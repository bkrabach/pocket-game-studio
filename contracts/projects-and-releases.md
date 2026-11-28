# Projects and releases

Draft for owner review. The project store owns source, original assets, history, saved progress and recoverable publication. The release owner joins tested results to the library.

## Promises

1. Every game has a stable project identity. Draft source, immutable releases, play sessions and save slots have distinct identities. Rename and archive retain those relationships and the conversation. Publishing does not change an active play session's files or overwrite player progress.
2. Source history retains original assets, launch configuration and dependencies needed to reproduce a release. Derived packages may be rebuilt or evicted when the retained source is sufficient. Runtime import data necessary to open a retained playable package remains intact or is reproducible and checked before launch.
3. A release becomes available through an atomic, recoverable library operation after its declared checks pass. The library points to the exact tested package and relevant engine dependency. The maker verifies that My games selects and launches it. Requests for an early playable prototype and a qualified release carry their respective stated criteria.
4. New versions preserve compatible saves. A necessary migration records its source version, keeps recovery data and verifies the migrated result. Selecting an older game cannot silently destroy a newer save. A new game always has an explicit path. Private tests use separate saves.
5. Players can make a retained version current or create an editable copy with understandable consequences. Rebuilding an archived package reports that wait honestly. Restore retains later creative history and checks save compatibility before play.
6. Storage accounting covers source snapshots, originals, packages, previews, clips, logs and private tests on their actual volumes. Before a job writes substantial data, the system checks room and recovery needs. Cleanup verifies retained references and active use before removing derived or duplicate bytes. Material needed for unresolved findings, pending operations and rollback remains reachable.
7. A low-space failure preserves the working project and last playable release. Recovery can reclaim verified disposable data and resume the intended work. The user sees what is recoverable and what requires a choice. Export includes portable source and asset history. Local Git is an optional implementation, with a usable export path.

## Check

Publish during an active play session, interrupt publication before acknowledgement, and restore an older version. Confirm the running files and personal progress survive. Fill the build volume to its reserve and retry after verified cleanup. Remove a derived cache and reconstruct a playable game, including textures. Archive and restore a project with multiple saves and its conversation.

## Left open

Exact cache budgets, automatic retention counts and archive destination are proposals in [review decisions](../docs/review.md). The storage implementation must demonstrate restorability before using it to justify removal.
