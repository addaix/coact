# About this build

This documentation was built on **2026-12-24 13:23 UTC** from commit 29db939 on branch main, for **coact 0.0.5** (from pyproject.toml).

#### NOTE
Nothing suggests a mismatch: the tree was clean at the commit above, and the documented version is the one on PyPI.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | 29db939e176bb020cea592ea3ce10755b9a3f984 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/coact          |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/coact                                                                  |
| Run          | 51593694505                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 29db939e176bb020cea592ea3ce10755b9a3f984 (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.32  |
| Sphinx   | 9.1.1   |
| docutils | 0.22.4  |
| Python   | 3.12.16 |

## Configuration as resolved

|               |                                         |
|---------------|-----------------------------------------|
| theme         | auto (Sphinx theme sphinxawesome_theme) |
| accent        | #20691f                                 |
| api_generator | autosummary                             |
| ignore        | tests/, scrap/, examples/               |
| agent_outputs | true                                    |
| aggregates    | md                                      |
| ai_artifacts  | true                                    |

## Package on PyPI

Latest release: 0.0.5, the same as the documented version.

## Reproduce

```bash
git clone https://github.com/addaix/coact && cd coact
git checkout 29db939e176bb020cea592ea3ce10755b9a3f984
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
