# HAMS Shared Agents

This directory contains the custom Antigravity agent skills, workflows, and rules used across the `hams_open` project.

## Purpose
These agents and skills provide automated assistance for tasks such as codebase reviews, documentation generation, Odoo development, linter compliance, and testing. They define the specific behavioral guidelines and orchestration mechanisms (like the divide-and-conquer architecture) necessary for contributing to the project.

## Usage
The skills defined in this directory are automatically loaded by the Antigravity agent when the workspace is properly configured. They provide context, guidelines, and tools that the agent can trigger when performing specific tasks.

## To-do notes need no pull request
Updating, moving or closing a to-do note needs NO pull request, and notes-only PRs are not allowed (Bruce, 2026-11-23, restated 2026-12-21). Push with `python3 devbox_tools/direct_note.py edit|write|move <path> ...` (`move <path> history` closes a to-do), never plain `git push`; a rejection with "Changes must be made through a pull request" means the wrong tool. Docs, claims and non-code markdown may also go this way; code, tests, manifests, data and configs still need a PR.
