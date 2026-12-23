// SwiftCopyMenu.dll - "Paste with SwiftCopy" in the Windows 11 right-click menu.
//
// Store (MSIX) apps can't add classic registry menu entries, and Windows 11's main menu
// only shows packaged IExplorerCommand handlers. This tiny COM class is that handler:
// the Store package declares it (AppxManifest.xml: desktop4:FileExplorerContextMenus +
// com:SurrogateServer), Windows loads it in a COM surrogate, and Invoke() starts
//     SwiftCopy.exe --paste "<folder>"
// from the same package folder. It shows only while files are on the clipboard.
//
// Build (Developer Command Prompt):
//   cl /nologo /LD /EHsc /O2 /DUNICODE /D_UNICODE SwiftCopyMenu.cpp /link /DEF:SwiftCopyMenu.def
//      ole32.lib shell32.lib shlwapi.lib user32.lib /OUT:SwiftCopyMenu.dll

#include <windows.h>
#include <shlobj.h>
#include <shobjidl.h>
#include <shlwapi.h>
#include <new>
#include <string>

// {C07A55DB-33C3-4F33-B707-5237805453F8} - must match AppxManifest.xml
static const CLSID CLSID_SwiftCopyPaste =
    {0xc07a55db, 0x33c3, 0x4f33, {0xb7, 0x07, 0x52, 0x37, 0x80, 0x54, 0x53, 0xf8}};

static HMODULE g_module = nullptr;
static long g_objects = 0;
static long g_locks = 0;

static std::wstring PackageFolder() {
    wchar_t path[MAX_PATH * 2] = {};
    GetModuleFileNameW(g_module, path, ARRAYSIZE(path));
    PathRemoveFileSpecW(path);
    return path;
}

class PasteCommand : public IExplorerCommand {
    long m_ref = 1;

public:
    PasteCommand() { InterlockedIncrement(&g_objects); }
    virtual ~PasteCommand() { InterlockedDecrement(&g_objects); }

    // IUnknown
    IFACEMETHODIMP QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == __uuidof(IExplorerCommand)) {
            *ppv = static_cast<IExplorerCommand *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    IFACEMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    IFACEMETHODIMP_(ULONG) Release() override {
        long r = InterlockedDecrement(&m_ref);
        if (r == 0) delete this;
        return r;
    }

    // IExplorerCommand
    IFACEMETHODIMP GetTitle(IShellItemArray *, LPWSTR *name) override {
        return SHStrDupW(L"Paste with SwiftCopy", name);
    }
    IFACEMETHODIMP GetIcon(IShellItemArray *, LPWSTR *icon) override {
        std::wstring s = PackageFolder() + L"\\SwiftCopy.exe,0";
        return SHStrDupW(s.c_str(), icon);
    }
    IFACEMETHODIMP GetToolTip(IShellItemArray *, LPWSTR *tip) override {
        *tip = nullptr;
        return E_NOTIMPL;
    }
    IFACEMETHODIMP GetCanonicalName(GUID *guid) override {
        *guid = CLSID_SwiftCopyPaste;
        return S_OK;
    }
    IFACEMETHODIMP GetState(IShellItemArray *, BOOL, EXPCMDSTATE *state) override {
        // Only offer it when there's something to paste (files copied or cut).
        *state = IsClipboardFormatAvailable(CF_HDROP) ? ECS_ENABLED : ECS_HIDDEN;
        return S_OK;
    }
    IFACEMETHODIMP Invoke(IShellItemArray *items, IBindCtx *) override {
        if (!items) return E_INVALIDARG;
        DWORD count = 0;
        if (FAILED(items->GetCount(&count)) || count == 0) return E_INVALIDARG;
        IShellItem *item = nullptr;
        HRESULT hr = items->GetItemAt(0, &item);
        if (FAILED(hr)) return hr;
        PWSTR folder = nullptr;
        hr = item->GetDisplayName(SIGDN_FILESYSPATH, &folder);
        item->Release();
        if (FAILED(hr)) return hr;

        std::wstring exe = PackageFolder() + L"\\SwiftCopy.exe";
        std::wstring dir = folder;
        CoTaskMemFree(folder);
        if (!dir.empty() && dir.back() == L'\\') dir.push_back(L'\\');  // keep "D:\" valid inside quotes
        std::wstring args = L"--paste \"" + dir + L"\"";

        SHELLEXECUTEINFOW sei = {sizeof(sei)};
        sei.fMask = SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI;
        sei.lpFile = exe.c_str();
        sei.lpParameters = args.c_str();
        sei.nShow = SW_SHOWNORMAL;
        return ShellExecuteExW(&sei) ? S_OK : HRESULT_FROM_WIN32(GetLastError());
    }
    IFACEMETHODIMP GetFlags(EXPCMDFLAGS *flags) override {
        *flags = ECF_DEFAULT;
        return S_OK;
    }
    IFACEMETHODIMP EnumSubCommands(IEnumExplorerCommand **e) override {
        *e = nullptr;
        return E_NOTIMPL;
    }
};

class Factory : public IClassFactory {
    long m_ref = 1;

public:
    IFACEMETHODIMP QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        if (riid == IID_IUnknown || riid == IID_IClassFactory) {
            *ppv = static_cast<IClassFactory *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    IFACEMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    IFACEMETHODIMP_(ULONG) Release() override {
        long r = InterlockedDecrement(&m_ref);
        if (r == 0) delete this;
        return r;
    }
    IFACEMETHODIMP CreateInstance(IUnknown *outer, REFIID riid, void **ppv) override {
        if (outer) return CLASS_E_NOAGGREGATION;
        PasteCommand *cmd = new (std::nothrow) PasteCommand();
        if (!cmd) return E_OUTOFMEMORY;
        HRESULT hr = cmd->QueryInterface(riid, ppv);
        cmd->Release();
        return hr;
    }
    IFACEMETHODIMP LockServer(BOOL lock) override {
        if (lock) InterlockedIncrement(&g_locks); else InterlockedDecrement(&g_locks);
        return S_OK;
    }
};

STDAPI DllGetClassObject(REFCLSID clsid, REFIID riid, void **ppv) {
    if (clsid != CLSID_SwiftCopyPaste) return CLASS_E_CLASSNOTAVAILABLE;
    Factory *f = new (std::nothrow) Factory();
    if (!f) return E_OUTOFMEMORY;
    HRESULT hr = f->QueryInterface(riid, ppv);
    f->Release();
    return hr;
}

STDAPI DllCanUnloadNow() { return (g_objects == 0 && g_locks == 0) ? S_OK : S_FALSE; }

BOOL APIENTRY DllMain(HMODULE module, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_module = module;
        DisableThreadLibraryCalls(module);
    }
    return TRUE;
}
