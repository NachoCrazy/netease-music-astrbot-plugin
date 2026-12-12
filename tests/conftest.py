"""Make the whole suite share one AstrBot stub before any test module imports main.py.

Several PRs shipped their own minimal stub, each with a slightly different shape.
Once one of them landed in ``sys.modules`` first, another module's
``from astrbot.core.star.filter.command import GreedyStr`` blew up with
"ModuleNotFoundError: 'astrbot.core' is not a package".

``tests/_support.py`` now carries the superset stub (components, ``GreedyStr``,
``MessageChain``, plus the recording logger ``LOG`` used by the log assertions).
Installing it here, before collection, means:

* modules that bring their own stub detect ``_is_test_stub`` / a present
  ``astrbot`` module and skip their own registration;
* every module and every fresh copy of ``main.py`` sees the same component
  classes and the same logger, so ``isinstance`` checks and log assertions hold
  no matter which test file runs first.

Tests stay fully offline: no AstrBot, no network.
"""

from _support import install_astrbot_stubs

install_astrbot_stubs()
