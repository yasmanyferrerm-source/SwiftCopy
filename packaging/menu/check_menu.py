"""CI check: create SwiftCopy's right-click menu handler through COM (as Explorer would,
via the installed Store package) and read its title."""
import sys

import comtypes
import comtypes.client
from comtypes import GUID, COMMETHOD, HRESULT, IUnknown
from ctypes import POINTER, c_void_p, c_wchar_p, byref

CLSID = GUID("{C07A55DB-33C3-4F33-B707-5237805453F8}")


class IExplorerCommand(IUnknown):
    _iid_ = GUID("{a08ce4d0-fa25-44ab-b57c-c7b1c323e0b9}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetTitle", (["in"], c_void_p, "items"), (["out"], POINTER(c_wchar_p), "name")),
    ]


comtypes.CoInitialize()
try:
    cmd = comtypes.client.CreateObject(CLSID, clsctx=comtypes.CLSCTX_LOCAL_SERVER | comtypes.CLSCTX_INPROC_SERVER,
                                       interface=IExplorerCommand)
    title = cmd.GetTitle(None)
    print("menu handler title:", title)
    sys.exit(0 if title == "Paste with SwiftCopy" else 1)
except Exception as e:  # noqa: BLE001
    print("couldn't create the menu handler:", repr(e))
    sys.exit(1)
