# Studio Canvas First Implementation Plan
> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Rebalance workbench around the drawing without touching CAD generation.
**Architecture:** Preserve the existing Studio shell IDs and CAD event handlers; add a small localized controller for the parameter drawer. Scope the visual refresh to Studio assets.
**Tech stack:** Existing Python shell assembler, HTML/CSS, vanilla JavaScript, pytest and local browser.
**Spec:** docs/superpowers/specs/2026-12-08-studio-canvas-first-design.md

## Global constraints
No production dependencies, file format or backend behavior changes; work in a separate branch.

## Review focus
Drawer focus and Escape; mobile overflow and fit; supported contrast incl. decreased transparency; canvas pan/zoom/select; layer popovers and download identity.

- [x] Add packaged-shell contract for default closed drawer and wiring, then observe red.
- [x] Add a native toggle controller; ensure Escape ignores already handled popup actions and restores focus; style the workspace and visual palette without moving existing node identities.
- [x] Run packaged shell tests plus Studio CAD regressions; open a DXF in Studio and verify the workbench, shortcuts, resize, preview and export as available.
- [x] Record limitations, verify diff, commit to the isolated branch only.

Evidence: 41 targeted tests passed. On Mac WebKit, the same layout passed at 1280px and 390px, including keyboard focus return and no horizontal scrolling. A synthetic DXF uploaded in the running Studio passed zoom, point selection, box selection, layer hide/show and export with the original SHA-256. Chrome and Windows browser layout are not covered by that WebKit check.

Follow-up from the live capture: grouped driver badges into a native disclosure, lightened the existing layer panel, cleared the HUD/layout-tab overlap, and verified fitting to the unobstructed drawing area above the glass dock.
