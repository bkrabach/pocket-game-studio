# Product decisions

## Recorded direction

**The product is Pocket Game Studio.** Families and hobbyists lead the experience. A player describes a game, plays it and gives feedback. Advanced development controls remain available when needed. The initial public package is a development preview while installation, recovery and automated verification mature.

**Authorized ongoing improvement can publish verified local updates automatically.** Progress is visible, rollback remains available, and an active play session continues on its current version. Public distribution has separate authority.

**The handheld is a complete execution host.** Project files, tools, builds, saved progress and coordination live locally. Internet model and transcription services remain explicit dependencies. The first hardware focus is the Anbernic RG DS Plus, with portable experiences growing through qualification.

**Creative freedom and reuse reinforce one another.** The team may create new engines and mechanics and extract useful pieces as games reveal repeated needs. A piece earns broad claims through independent uses.

## Decisions still to make

| Decision | Proposed next direction | What we need to resolve |
| --- | --- | --- |
| Family access | Adult-managed installation with simple player profiles | Who can configure accounts, delete progress, share games or authorize spending? |
| Retention | Keep current and recent known-good packages ready, retain versioned source/originals for older work | What disk budget and recovery delay feel acceptable? Which evidence deserves long retention? |
| First supported installation | Qualify the Anbernic first-run experience alongside the portable preview | Which firmware versions and dependencies will be supported and maintained? |
| Maker responsiveness | Keep direction/status/cancellation available while workers run | What measurable response time is practical during foreground play on constrained hardware? |
| Sharing | Begin with explicit export/import of a game | Which assets and dependencies travel, how are versions identified, and how do recipients retain ownership? |
| Co-op | Qualify two-player LAN exploration before expanding | How do progression, guest saves and drop-in/out ownership work? |
| Quality | Agree concrete playable journeys, craft criteria and performance for each game | How will exploratory testing expose confusion beyond a scripted successful route? |

## How we review changes

The vision describes the intended experience. Contracts state the promises contributors rely on. Status and test results record current evidence. Changes to shared promises identify affected consumers and decisions. Ordinary implementation continues within accepted authority.

Review realistic situations, including changed priorities during a build, a network break after an image edit, starting play during an import, and restoring a previous game version. In each case, identify who owns the outcome, which saved facts permit recovery, what the player sees and what evidence establishes success.

The documentation follows [Amplifier Converge](https://github.com/microsoft/amplifier-converge/tree/9c785283c6ef16782ad7847e3ef3ddc8ac7e6462). Review the [vision](VISION.md) and [contracts](../contracts/README.md) together. A public draft invites discussion and does not establish that every promise is already implemented.
