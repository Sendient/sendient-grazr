# grazr — infrastructure

## How it's deployed

Installed as a herdr plugin from this repo (`herdr-plugin.toml`), tagged `0.x.y-sendient.n`. No hosted service. (source: README.md, CHANGELOG.md)

## Environments

Each operator's own machine. State lives under the plugin state dir (`~/.grazr` or herdr's plugin dirs); credentials in the OS keychain or a file store. (source: README.md)

## Operational notes

Tests: `python3 -m unittest test_grazr`. The repo has no CI beyond that.
