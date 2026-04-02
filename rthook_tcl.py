import os, sys
if hasattr(sys, '_MEIPASS'):
    _tcl = os.path.join(sys._MEIPASS, '_tcl_data')
    _tk  = os.path.join(sys._MEIPASS, '_tk_data')
    if os.path.isdir(_tcl):
        os.environ['TCL_LIBRARY'] = _tcl
    if os.path.isdir(_tk):
        os.environ['TK_LIBRARY'] = _tk
