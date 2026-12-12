# libvt-native

Optional native packed-row engine for [libvt](https://libvt.git-pull.com). Install it
with `pip install libvt[native]`; libvt loads it at the first `Terminal` construction
and falls back to pure Python without a message when it cannot be used.
`LIBVT_IMPLEMENTATION=python` never loads it; `LIBVT_IMPLEMENTATION=native` raises
when it cannot be used.
