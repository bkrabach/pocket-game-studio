# Pocket Game Studio contracts

Draft for owner review. Each contract proposes an authoritative home for a set of promises. Verification status belongs in [current state](../docs/status.md) and linked evidence. The product owner accepts or revises commitments. The maker coordinates game outcomes, and the Pocket Game Studio maintainer coordinates product and shared-component integration.

| Contract | Accountable responsibility | Who relies on it |
| --- | --- | --- |
| [Creation and play](creation-and-play.md) | Experience owner | Players, maker, game developers |
| [Agent team and continuity](agent-team.md) | Maker and orchestration owner | Player, specialists, integrations |
| [Game host and observation](game-host.md) | Device host owner with engine adapter owners | Games, player, playtester, editor |
| [Projects and releases](projects-and-releases.md) | Project store and release owner | Players, agents, library |
| [Verification and learning](verification-and-learning.md) | QA owner, maker accountable for delivery | Players and contributing specialists |
| [Agent engines and connections](engines-and-connections.md) | Integration owner with upstream owners | Experiences, accounts, tools |
| [Reusable game pieces](reusable-game-pieces.md) | Piece owner, maker responsible for adoption | Game developers and future projects |

These are responsibility boundaries. One person or agent may own several, and an assignment names the actual owner. Splitting repositories is justified when it improves independent work and comprehension enough to repay the integration cost.

Changes to promises identify affected consumers, reason and acceptance evidence. The product owner decides changes in product direction. Integration owners coordinate changes to upstream interfaces with the upstream owners. Routine implementation proceeds within existing authority. Draft wording alone grants no deployment, spending or external publication authority.
