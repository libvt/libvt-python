# Configuration & Runtime

Emulation config, host profiles, error hierarchy, optional native engine
controls and compatibility module paths.

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Config & Theme
:link: config/index
:link-type: doc

`libvt.config` — configure host policy, resource limits and initial theme.
:::

:::{grid-item-card} Guest Profiles
:link: profiles/index
:link-type: doc

`libvt.profiles` — select `DEFAULT`, `GHOSTTY`, `KITTY`, `XTERM` or `LINUX_CONSOLE`.
:::

:::{grid-item-card} Exceptions
:link: errors/index
:link-type: doc

`libvt.errors` — inspect protocol, wait timeout, session and replay failures.
:::

:::{grid-item-card} Native Engine
:link: accelerator/index
:link-type: doc

`libvt.contrib.accelerator` — check status, inspect counters or select an engine.
:::

:::{grid-item-card} Module Paths
:link: module-paths
:link-type: doc

`libvt.grid`, `libvt.contrib` and compatibility import locations.
:::

::::

```{toctree}
:hidden:

config/index
profiles/index
errors/index
accelerator/index
module-paths
```
