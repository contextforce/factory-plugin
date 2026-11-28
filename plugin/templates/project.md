# Project notes for the factory agents

The project-specific parts of the agents from the `factory` plugin. Each agent
reads this file next to `AGENTS.md`.

## What the app is

One paragraph: what the app does, its stack, and where it runs.

## Security hot spots

- The places a change can leak data or let the wrong person in: auth and
  sessions, permission checks, input that reaches a database, a shell or HTML,
  and secrets.

## Design tokens and UI

Where the app's colours, spacing and components live, which paths are UI
paths (a diff touching them is a UI change), and how the tester opens the app
to try a change.

## Users

Who uses the app, and on what devices.

## Approve and escalate

The approver may approve, without a human:

- the kinds of change that are safe to merge once the reviews pass.

### Always escalate

The approver escalates when the change:

- changes deploy, hosting or CI config;
- could drop or rewrite production data;
- adds a dependency;
- rests on a product or business call;
- goes outside the intake Scope;
- has a UI or UX surface.
