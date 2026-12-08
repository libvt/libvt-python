Run the companion programs
==========================

Run these programs from the unpacked source distribution with the Python
package installed. Each guide links to the source and identifies what its
smoke check verifies.

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: Open the Tk terminal
      :link: companion-gui
      :link-type: doc

      Draw styled cells, deliver keyboard input and verify native resize.

   .. grid-item-card:: Run the JavaScript port
      :link: companion-port
      :link-type: doc

      Feed the same split-byte fixtures to the independent ESM and Python engines.

   .. grid-item-card:: Select a native scanner
      :link: companion-scanner
      :link-type: doc

      Compare a C printable-run scanner with the Python implementation.

   .. grid-item-card:: Drive two child panes
      :link: companion-mux
      :link-type: doc

      Route keys and cursor-position replies to the selected child.

.. toctree::
   :hidden:

   companion-gui
   companion-port
   companion-scanner
   companion-mux
