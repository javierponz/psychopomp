# psychopomp
Hermes Agent plugin: a weekly Book of your life plus sealed letters, carried by a dead man's switch. Entry for the Nous Hermes Agent Plugin Hackathon (due 2026-11-11 17:00 EST). Live: https://github.com/javierponz/psychopomp

## Commands
- Check (before every commit and push): `./scripts/check.sh`
- Dev: `ln -s "$PWD" ~/.hermes/plugins/psychopomp && hermes plugins enable psychopomp`
- Deploy: push to main, then bump `sha` in the catalog entry PR (`docs/catalog-entry.yaml` → NousResearch/hermes-agent `plugin-catalog/psychopomp.yaml`)

## Stack
Python plugin SDK (`hermes_sdk`, Hermes >=1.1.0): no `register(ctx)`, no Hermes internals. After changing tools or hooks run `hermes plugins manifest .`. Nous catalog CI rejects non-SDK plugins from 2027-01-31.

## Non-negotiables
1. Letters never leave without the witness's code; keep that invariant tested in `tests/test_core.py`.
2. Sealed letter bodies never appear in any view, tool result or log.
3. Follow Nous' catalog rules (public surfaces only, no core patches, disclosures in README); not the usual technoir.cloud deploy rules.
4. Pareto: scope is Book + letters + the watch + rehearsal; nothing else until after the hackathon.
5. Tone: vitalist and hopeful, never morbid (faith, hope, love, gratitude, forgiveness first). Words: "witness", "keep watch", "rest"; never "switch", "armed" or "trusted contact" in user-facing text.
