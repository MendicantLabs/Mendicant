# Notices and attribution

## Upstream code attribution

Mendicant includes code originally written by **ARCANGEL0** and contributors.
Those upstream portions remain under the MIT License, with their copyright
notices and MIT terms preserved and attributed here. Mendicant's own code,
and the combined work when distributed, is licensed under the GNU Affero
General Public License, version 3 (SPDX: `AGPL-3.0-only`); see `LICENSE`
for the full terms.

All Python imports, package data, configuration directories, environment
variables, MCP server names, and internal namespaces now live exclusively under
`mendicant` (for example `mendicant.db`, `mendicant.tui`, `mendicant.agents`).
There is no separate `mendicant`-external package namespace left to install.

## Companion artwork

Companion sprites in `mendicant/assets/pets/` retain their individual artist
credits recorded in `mendicant/pets/catalog.py` and ship inside the wheel.

## Third-party runtime components

Mendicant's Python dependencies are listed in `pyproject.toml`; their license
terms ship in each installed distribution's metadata. Dependency license review
for the beta is maintained in the upstream contributor repository (not part of
this operator package).

## Frontend third-party components (`web/`)

The M0 frontend scaffold in `web/` declares these runtime packages in
`web/package-lock.json` (their full license texts ship inside each npm package
and are not vendored into this repository's git tree):

- `react` and `react-dom`: MIT License, Meta Platforms, Inc. and affiliates.
- `@xyflow/react` (React Flow): MIT License, xyflow GmbH and contributors.
- `tailwindcss` and `tailwind-merge`: MIT License, Tailwind Labs and contributors.
- `clsx`: MIT License, Luke Edwards and contributors.
- `class-variance-authority`: Apache License 2.0, Joe Bell and contributors.
- `lucide-react` (Lucide icons): ISC License, Lucide contributors (and Feather
  icons, MIT License, where derived).
- UI primitives under `web/src/components/ui/` follow shadcn/ui patterns
  (shadcn/ui, MIT License); they are original minimal components written for
  Mendicant, not copied from external reference projects.

Python runtime and development dependencies are declared in `pyproject.toml`
and hash-pinned in `requirements.lock` and `requirements-dev.lock`. License-
relevant notes are recorded in `docs/mendicant/known-limitations.md`,
including `svglib` (LGPL-3.0-or-later, consumed unmodified via `xhtml2pdf`).
