# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
update — the ``sysforge update`` verb.

``command`` runs the phases; each other module is one phase's work or a type
they share. Imports go one way: ``command`` imports the rest, and none of them
imports ``command``. Calls between them are module-qualified
(``sync._sync_sources(...)``), so a test patches a function in the module that
defines it.

    command   the phases, the verb and its flags
    assemble  phase 1: which packages are in scope
    sync      phase 2: source sync
    version   phase 3: is there a newer version of one pkgbase
    split     members of a split pkgbase, after the version check
    summary   phase 4 and the end-of-run block, as text
    plan      what the run is about to change, for the confirmation
    result    the per-package result type
    common    constants and predicates more than one phase needs
"""
from sysforge.update.command import UpdateVerb, cmd_update

__all__ = ["UpdateVerb", "cmd_update"]
