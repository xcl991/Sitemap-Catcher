#include <windows.h>
#include <commctrl.h>
#include <shlobj.h>
#include <shobjidl.h>
#include <shellapi.h>
#include <algorithm>
#include <charconv>
#include <cstdint>
#include <map>
#include <memory>
#include <string>
#include <utility>
#include <vector>
#include "resource.h"

namespace {
using std::string;
using std::wstring;

struct Handle {
    HANDLE value = nullptr;
    Handle() = default;
    explicit Handle(HANDLE h) : value(h == INVALID_HANDLE_VALUE ? nullptr : h) {}
    Handle(const Handle &) = delete;
    Handle &operator=(const Handle &) = delete;
    Handle(Handle &&other) noexcept : value(std::exchange(other.value, nullptr)) {}
    Handle &operator=(Handle &&other) noexcept {
        reset(std::exchange(other.value, nullptr));
        return *this;
    }
    ~Handle() { reset(); }
    void reset(HANDLE h = nullptr) {
        if (value) CloseHandle(value);
        value = h;
    }
    explicit operator bool() const { return value != nullptr; }
};

struct Scan {
    Handle process, control, log, typedFile;
    string line;
    bool skipping = false, stopping = false;
    wstring summary, result;
};

HWND window;
wstring input, output, published;
std::unique_ptr<Scan> scan;
bool closing = false;
const UINT_PTR pollTimer = 1;

struct Failure { wstring message; };
[[noreturn]] void fail(const wstring &context, DWORD code = GetLastError()) {
    wchar_t msg[512]{};
    FormatMessageW(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS, nullptr, code,
                   0, msg, 512, nullptr);
    throw Failure{context + L"\n" + msg};
}
void warn(const wstring &message) { MessageBoxW(window, message.c_str(), L"Sitemap Bot", MB_OK | MB_ICONWARNING); }
HWND control(int id) { return GetDlgItem(window, id); }
void label(int id, const wstring &text) { SetDlgItemTextW(window, id, text.c_str()); }

wstring value(int id) {
    HWND edit = control(id);
    int length = GetWindowTextLengthW(edit);
    std::vector<wchar_t> buffer(static_cast<size_t>(length) + 1);
    return wstring(buffer.data(), GetWindowTextW(edit, buffer.data(), length + 1));
}
wstring fromUtf8(const string &utf8) {
    if (utf8.empty()) return {};
    int chars = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    wstring out(chars, L'\0');
    if (chars) MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(), static_cast<int>(utf8.size()), out.data(), chars);
    return out;
}
string toUtf8(const wstring &str) {
    if (str.empty()) return {};
    int bytes = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, str.data(), static_cast<int>(str.size()), nullptr, 0, nullptr, nullptr);
    if (!bytes) fail(L"Teks domain tidak dapat dienkode.");
    string out(bytes, '\0');
    WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, str.data(), static_cast<int>(str.size()), out.data(), bytes, nullptr, nullptr);
    return out;
}
wstring join(const wstring &dir, const wstring &name) {
    return !dir.empty() && dir.back() == L'\\' ? dir + name : dir + L"\\" + name;
}
wstring knownFolder(REFKNOWNFOLDERID id) {
    PWSTR dir = nullptr;
    if (FAILED(SHGetKnownFolderPath(id, KF_FLAG_DONT_VERIFY, nullptr, &dir))) return {};
    wstring path(dir);
    CoTaskMemFree(dir);
    return path;
}
wstring helperPath() {
    std::vector<wchar_t> path(32768);
    DWORD count = GetModuleFileNameW(nullptr, path.data(), static_cast<DWORD>(path.size()));
    if (!count || count >= path.size()) fail(L"Lokasi aplikasi tidak dapat dibaca.");
    wstring name(path.data(), count);
    return join(name.substr(0, name.find_last_of(L'\\')), L"sitemap-bot.exe");
}

template<class T> struct ComRelease { void operator()(T *p) const { if (p) p->Release(); } };
template<class T> using Com = std::unique_ptr<T, ComRelease<T>>;
wstring pick(bool folder) {
    IFileOpenDialog *raw = nullptr;
    HRESULT hr = CoCreateInstance(CLSID_FileOpenDialog, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&raw));
    if (FAILED(hr)) fail(L"Pemilih berkas tidak dapat dibuka.", hr);
    Com<IFileOpenDialog> dialog(raw);
    FILEOPENDIALOGOPTIONS options{};
    dialog->GetOptions(&options);
    dialog->SetOptions(options | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_NOCHANGEDIR |
                       (folder ? FOS_PICKFOLDERS : FOS_FILEMUSTEXIST));
    dialog->SetTitle(folder ? L"Pilih folder hasil" : L"Pilih daftar domain");
    if (folder) {
        dialog->SetOkButtonLabel(L"Pilih folder");
        IShellItem *start = nullptr;
        if (!output.empty() && SUCCEEDED(SHCreateItemFromParsingName(output.c_str(), nullptr, IID_PPV_ARGS(&start)))) {
            Com<IShellItem> item(start);
            dialog->SetFolder(start);
        }
    } else {
        const COMDLG_FILTERSPEC types[] = {{L"Daftar domain (*.txt)", L"*.txt"}, {L"Semua berkas", L"*.*"}};
        dialog->SetFileTypes(2, types);
    }
    hr = dialog->Show(window);
    if (hr == HRESULT_FROM_WIN32(ERROR_CANCELLED)) return {};
    if (FAILED(hr)) fail(L"Pemilih berkas gagal.", hr);
    IShellItem *selected = nullptr;
    if (FAILED(hr = dialog->GetResult(&selected))) fail(L"Pilihan tidak dapat dibaca.", hr);
    Com<IShellItem> item(selected);
    PWSTR path = nullptr;
    if (FAILED(hr = item->GetDisplayName(SIGDN_FILESYSPATH, &path))) fail(L"Alamat berkas tidak tersedia.", hr);
    wstring result(path);
    CoTaskMemFree(path);
    return result;
}

bool typed() { return IsDlgButtonChecked(window, ID_TYPED) == BST_CHECKED; }
void refresh() {
    bool manual = typed(), idle = !scan;
    for (int id : {ID_TYPED, ID_FILE, ID_EDITOR, ID_PICK_FILE, ID_OUTPUT, ID_PICK_OUTPUT, ID_PROXY, ID_WORKERS, ID_IGNORE_ROBOTS})
        EnableWindow(control(id), idle);
    for (int id : {ID_EDITOR, ID_HINT}) ShowWindow(control(id), manual ? SW_SHOW : SW_HIDE);
    for (int id : {ID_PICK_FILE, ID_FILE_NAME}) ShowWindow(control(id), manual ? SW_HIDE : SW_SHOW);
    EnableWindow(control(ID_START), idle && !output.empty() && (manual ? GetWindowTextLengthW(control(ID_EDITOR)) > 0 : !input.empty()));
    EnableWindow(control(ID_STOP), scan && !scan->stopping);
    for (int id : {ID_MAPS, ID_URLS, ID_ERRORS, ID_FOLDER}) EnableWindow(control(id), idle && !published.empty());
}
struct CiLess {
    bool operator()(const wstring &a, const wstring &b) const {
        return CompareStringOrdinal(a.data(), static_cast<int>(a.size()), b.data(), static_cast<int>(b.size()), TRUE) == CSTR_LESS_THAN;
    }
};
std::vector<wchar_t> environment(const wstring &proxy) {
    std::map<wstring, wstring, CiLess> env;
    LPWCH inherited = GetEnvironmentStringsW();
    if (!inherited) fail(L"Konfigurasi Windows tidak dapat dibaca.");
    for (auto p = inherited; *p; p += wcslen(p) + 1) {
        // Drive-local working directories use the form =C:=C:\path.
        const wchar_t *eq = wcschr(p + 1, L'=');
        if (eq) env[wstring(p, static_cast<size_t>(eq - p))] = eq + 1;
    }
    FreeEnvironmentStringsW(inherited);
    env[L"SITEMAP_BOT_GUI"] = L"1";
    env[L"SITEMAP_BOT_CANCEL_STDIN"] = L"1";
    if (!proxy.empty()) {
        for (auto key : {L"http_proxy", L"https_proxy"}) {
            env.erase(key);
            env.emplace(key, proxy);
        }
    }
    std::vector<wchar_t> block;
    for (auto &pair : env) {
        block.insert(block.end(), pair.first.begin(), pair.first.end());
        block.push_back(L'=');
        block.insert(block.end(), pair.second.begin(), pair.second.end());
        block.push_back(0);
    }
    block.push_back(0);
    return block;
}

// Quote an argv element for the Microsoft command-line parsing rules.
wstring quote(const wstring &arg) {
    wstring command = L"\"";
    size_t slashes = 0;
    for (auto c : arg) {
        if (c == L'\\') { ++slashes; continue; }
        command.append(c == L'\"' ? 2 * slashes + 1 : slashes, L'\\');
        command += c;
        slashes = 0;
    }
    command.append(2 * slashes, L'\\');
    return command + L"\"";
}
wstring typedInput(Scan &s) {
    wstring text = value(ID_EDITOR);
    if (text.find_first_not_of(L" \t\r\n") == wstring::npos) throw Failure{L"Masukkan setidaknya satu domain."};
    auto bytes = toUtf8(text);
    std::vector<wchar_t> dir(32768);
    DWORD count = GetTempPathW(static_cast<DWORD>(dir.size()), dir.data());
    if (!count || count >= dir.size()) fail(L"Folder sementara tidak tersedia.");
    GUID guid;
    wchar_t id[40];
    if (FAILED(CoCreateGuid(&guid)) || !StringFromGUID2(guid, id, 40)) throw Failure{L"Nama berkas sementara tidak dapat dibuat."};
    auto path = join(dir.data(), wstring(L"sitemap-domain-") + id + L".txt");
    // Closing our last handle also deletes the list if the desktop app is interrupted.
    s.typedFile = Handle(CreateFileW(path.c_str(), GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                    nullptr, CREATE_NEW, FILE_ATTRIBUTE_TEMPORARY | FILE_FLAG_DELETE_ON_CLOSE, nullptr));
    if (!s.typedFile) fail(L"Daftar domain sementara tidak dapat dibuat.");
    size_t at = 0;
    while (at < bytes.size()) {
        DWORD n = 0, chunk = static_cast<DWORD>(std::min<size_t>(bytes.size() - at, 1 << 20));
        if (!WriteFile(s.typedFile.value, bytes.data() + at, chunk, &n, nullptr) || !n) fail(L"Daftar domain sementara tidak dapat ditulis.");
        at += n;
    }
    return path;
}
void makePipe(Handle &read, Handle &write, bool childReads) {
    SECURITY_ATTRIBUTES attributes{sizeof(attributes), nullptr, TRUE};
    HANDLE r, w;
    if (!CreatePipe(&r, &w, &attributes, 0)) fail(L"Saluran untuk mesin pemindaian tidak tersedia.");
    read.reset(r);
    write.reset(w);
    if (!SetHandleInformation(childReads ? w : r, HANDLE_FLAG_INHERIT, 0)) fail(L"Saluran proses tidak dapat disiapkan.");
}
struct HandleList {
    std::vector<BYTE> bytes;
    LPPROC_THREAD_ATTRIBUTE_LIST list = nullptr;
    ~HandleList() { if (list) DeleteProcThreadAttributeList(list); }
    void init(HANDLE *handles, size_t count) {
        SIZE_T size = 0;
        InitializeProcThreadAttributeList(nullptr, 1, 0, &size);
        bytes.resize(size);
        auto ptr = reinterpret_cast<LPPROC_THREAD_ATTRIBUTE_LIST>(bytes.data());
        if (!InitializeProcThreadAttributeList(ptr, 1, 0, &size)) fail(L"Pewarisan saluran proses tidak tersedia.");
        list = ptr;
        if (!UpdateProcThreadAttribute(list, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles, sizeof(HANDLE) * count, nullptr, nullptr))
            fail(L"Saluran proses tidak dapat diwariskan.");
    }
};
void start() {
    if (scan) return;
    wstring proxy = value(ID_PROXY);
    if (!proxy.empty()) {
        size_t scheme = proxy.find(L"://");
        wstring name = proxy.substr(0, scheme);
        if ((name != L"http" && name != L"https" && name != L"socks4" && name != L"socks4a" && name != L"socks5" && name != L"socks5h") ||
            scheme == wstring::npos || proxy.size() <= scheme + 3 || proxy.find_first_of(L" \t\r\n") != wstring::npos)
            throw Failure{L"Periksa alamat proxy. Contoh: http://host:8080 atau socks5://host:1080."};
    }
    auto s = std::make_unique<Scan>();
    wstring file = typed() ? typedInput(*s) : input;
    wstring helper = helperPath();
    if (GetFileAttributesW(helper.c_str()) == INVALID_FILE_ATTRIBUTES) throw Failure{L"Mesin sitemap-bot.exe tidak ditemukan. Pasang kembali aplikasi atau ekstrak seluruh ZIP."};
    wstring command = quote(helper) + L" --file " + quote(file) + L" --output " + quote(output) + L" --workers " + quote(value(ID_WORKERS));
    if (IsDlgButtonChecked(window, ID_IGNORE_ROBOTS) == BST_CHECKED) command += L" --ignore-robots";
    auto env = environment(proxy);
    Handle stdinRead, logWrite;
    makePipe(stdinRead, s->control, true);
    makePipe(s->log, logWrite, false);
    HANDLE childHandles[] = {stdinRead.value, logWrite.value};
    HandleList handles;
    handles.init(childHandles, 2);
    STARTUPINFOEXW si{};
    si.StartupInfo.cb = sizeof(si);
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    si.StartupInfo.hStdInput = stdinRead.value;
    si.StartupInfo.hStdOutput = si.StartupInfo.hStdError = logWrite.value;
    si.lpAttributeList = handles.list;
    PROCESS_INFORMATION pi{};
    if (!SetTimer(window, pollTimer, 80, nullptr)) fail(L"Pemantauan proses tidak dapat dimulai.");
    if (!CreateProcessW(helper.c_str(), command.data(), nullptr, nullptr, TRUE, CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT |
                        EXTENDED_STARTUPINFO_PRESENT, env.data(), nullptr, &si.StartupInfo, &pi)) {
        DWORD error = GetLastError();
        KillTimer(window, pollTimer);
        fail(L"Mesin pemindaian tidak dapat dijalankan.", error);
    }
    CloseHandle(pi.hThread);
    s->process.reset(pi.hProcess);
    scan = std::move(s);
    published.clear();
    ShowWindow(control(ID_ERRORS), SW_HIDE);
    SendDlgItemMessageW(window, ID_PROGRESS, PBM_SETPOS, 0, 0);
    label(ID_STATUS, L"Memindai…");
    label(ID_DETAIL, L"Membaca daftar domain.");
    refresh();
}
void stop() {
    if (!scan || scan->stopping) return;
    scan->stopping = true;
    DWORD n = 0;
    WriteFile(scan->control.value, "cancel\n", 7, &n, nullptr);
    scan->control.reset();
    label(ID_STATUS, L"Menghentikan…");
    label(ID_DETAIL, L"Menunggu pemindaian selesai dan berkas sementara dibersihkan.");
    refresh();
}

// Explorer's "Copy as path" surrounds paths with quotes.
wstring pastedFolder(const wstring &raw) {
    auto first = raw.find_first_not_of(L" \t\r\n");
    if (first == wstring::npos) return {};
    auto last = raw.find_last_not_of(L" \t\r\n");
    wstring path = raw.substr(first, last - first + 1);
    if (path.size() > 1 && path.front() == L'"' && path.back() == L'"') path = path.substr(1, path.size() - 2);
    std::replace(path.begin(), path.end(), L'/', L'\\');
    return path;
}
bool drivePath(const wstring &s) {
    return s.size() >= 3 && ((s[0] >= L'A' && s[0] <= L'Z') || (s[0] >= L'a' && s[0] <= L'z')) &&
           s[1] == L':' && s[2] == L'\\';
}
bool absolutePath(const wstring &s) {
    if (drivePath(s)) return true;
    if (s.rfind(L"\\\\", 0) != 0 || s.rfind(L"\\\\?\\", 0) == 0 || s.rfind(L"\\\\.\\", 0) == 0) return false;
    auto sep = s.find(L'\\', 2);
    return sep != wstring::npos && sep > 2 && sep + 1 < s.size() && s[sep + 1] != L'\\';
}
int hexValue(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}
wstring fileUrl(const string &s) {
    if (s.rfind("file://", 0) != 0) return {};
    string path;
    for (size_t i = 7; i < s.size(); ++i) {
        char c = s[i];
        if (c == '%') {
            if (i + 2 >= s.size()) return {};
            int a = hexValue(s[i + 1]), b = hexValue(s[i + 2]);
            if (a < 0 || b < 0) return {};
            c = static_cast<char>((a << 4) | b);
            i += 2;
        } else if (c == '?' || c == '#') return {};
        if (c == '\0') return {};
        path += c;
    }
    wstring p = fromUtf8(path);
    std::replace(p.begin(), p.end(), L'/', L'\\');
    if (p.empty()) return {};
    if (p.front() == L'\\') p.erase(0, 1);
    else p = L"\\\\" + p;
    while (!p.empty() && p.back() == L'\\') p.pop_back();
    return absolutePath(p) ? p : L"";
}
wstring finalDirectory(const wstring &s) {
    Handle h(CreateFileW(s.c_str(), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
                         OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr));
    if (!h) return {};
    DWORD size = GetFinalPathNameByHandleW(h.value, nullptr, 0, 0);
    if (!size) return {};
    std::vector<wchar_t> buf(size);
    DWORD used = GetFinalPathNameByHandleW(h.value, buf.data(), size, 0);
    if (!used || used >= size) return {};
    wstring full(buf.data(), used);
    while (!full.empty() && full.back() == L'\\') full.pop_back();
    return full;
}
bool publishedChild(const wstring &path) {
    wstring root = finalDirectory(output), child = finalDirectory(path);
    if (root.empty() || child.size() <= root.size() + 1 || child[root.size()] != L'\\') return false;
    return CompareStringOrdinal(root.c_str(), static_cast<int>(root.size()), child.c_str(), static_cast<int>(root.size()), TRUE) == CSTR_EQUAL &&
        child.find(L'\\', root.size() + 1) == wstring::npos;
}
std::vector<string> splitTabs(const string &line) {
    std::vector<string> result;
    size_t pos = 0;
    while (true) {
        size_t end = line.find('\t', pos);
        result.push_back(line.substr(pos, end == string::npos ? end : end - pos));
        if (end == string::npos) return result;
        pos = end + 1;
    }
}
bool number(const string &s, uint64_t &n) {
    auto r = std::from_chars(s.data(), s.data() + s.size(), n);
    return r.ec == std::errc{} && r.ptr == s.data() + s.size();
}
void accept(const string &line) {
    if (line.rfind("SITEMAP_", 0) != 0) return;
    auto f = splitTabs(line);
    if (f[0] == "SITEMAP_RESULT" && f.size() == 2) {
        auto path = fileUrl(f[1]);
        if (!path.empty() && publishedChild(path)) scan->result = std::move(path);
    } else if (f[0] == "SITEMAP_TOTAL" && f.size() == 4) {
        uint64_t domains, maps, pages;
        if (number(f[1], domains) && number(f[2], maps) && number(f[3], pages))
            scan->summary = std::to_wstring(domains) + L" domain diperiksa · " + std::to_wstring(maps) + L" sitemap · " +
                            std::to_wstring(pages) + L" URL unik";
    } else if (f[0] == "SITEMAP_PROGRESS" && f.size() == 6 && !scan->stopping) {
        uint64_t done, total, maps, pages;
        if (!number(f[1], done) || !number(f[2], total) || done > total || !number(f[3], maps) || !number(f[4], pages)) return;
        label(ID_STATUS, std::to_wstring(done) + L" dari " + std::to_wstring(total) + L" domain");
        label(ID_DETAIL, f[5].empty() ? L"Mengambil sitemap." :
              fromUtf8(f[5]) + L" · " + std::to_wstring(maps) + L" sitemap · " + std::to_wstring(pages) + L" URL");
        SendDlgItemMessageW(window, ID_PROGRESS, PBM_SETPOS, total ? static_cast<WPARAM>(1000.0 * done / total) : 0, 0);
    }
}
void lineEnd() {
    if (!scan->skipping && !scan->line.empty()) {
        if (scan->line.back() == '\r') scan->line.pop_back();
        accept(scan->line);
    }
    scan->line.clear();
    scan->skipping = false;
}
void poll() {
    if (!scan) return;
    // Limit a single timer tick so large batches cannot monopolize the message loop.
    for (size_t read = 0; read < 128 * 1024;) {
        DWORD available = 0;
        if (!PeekNamedPipe(scan->log.value, nullptr, 0, nullptr, &available, nullptr) || !available) {
            if (WaitForSingleObject(scan->process.value, 0) == WAIT_OBJECT_0) {
                // Exit might have raced the first peek while the child was writing its final line.
                if (PeekNamedPipe(scan->log.value, nullptr, 0, nullptr, &available, nullptr) && available) continue;
                lineEnd();
                DWORD code = 1;
                GetExitCodeProcess(scan->process.value, &code);
                published = scan->result;
                bool cancelled = code == 130;
                wstring status = cancelled ? L"Dihentikan" : (code == 0 ? L"Selesai" :
                                 (code == 2 && !published.empty() ? L"Selesai sebagian" : L"Pemindaian gagal"));
                label(ID_STATUS, status);
                if (!scan->summary.empty()) label(ID_DETAIL, scan->summary);
                else if (cancelled) label(ID_DETAIL, L"Pemindaian dibatalkan.");
                else label(ID_DETAIL, L"Periksa akses ke daftar domain dan folder hasil. Kode keluar " + std::to_wstring(code) + L".");
                ShowWindow(control(ID_ERRORS), !published.empty() && code != 0 ? SW_SHOW : SW_HIDE);
                KillTimer(window, pollTimer);
                scan.reset();
                refresh();
                if (closing) EndDialog(window, 0);
            }
            return;
        }
        char bytes[8192];
        DWORD n = 0;
        if (!ReadFile(scan->log.value, bytes, std::min<DWORD>(available, sizeof(bytes)), &n, nullptr) || !n) return;
        read += n;
        for (DWORD i = 0; i < n; ++i) {
            if (bytes[i] == '\n') lineEnd();
            else if (!scan->skipping) {
                if (scan->line.size() < 131072) scan->line += bytes[i];
                else scan->skipping = true;
            }
        }
    }
}
void openResult(int id) {
    if (published.empty()) return;
    const wchar_t *file = id == ID_MAPS ? L"sitemaps.txt" : id == ID_URLS ? L"urls.txt" : id == ID_ERRORS ? L"errors.txt" : nullptr;
    wstring path = file ? join(published, file) : published;
    if (GetFileAttributesW(path.c_str()) == INVALID_FILE_ATTRIBUTES ||
        reinterpret_cast<INT_PTR>(ShellExecuteW(window, L"open", path.c_str(), nullptr, nullptr, SW_SHOWNORMAL)) <= 32)
        warn(L"Hasil tidak dapat dibuka. Periksa berkas di " + published);
}
void initialize(HWND h) {
    window = h;
    auto instance = GetModuleHandleW(nullptr);
    HICON icon = LoadIconW(instance, MAKEINTRESOURCEW(ID_APP));
    SendMessageW(window, WM_SETICON, ICON_BIG, reinterpret_cast<LPARAM>(icon));
    SendMessageW(window, WM_SETICON, ICON_SMALL, reinterpret_cast<LPARAM>(icon));
    CheckRadioButton(window, ID_TYPED, ID_FILE, ID_TYPED);
    SendDlgItemMessageW(window, ID_EDITOR, EM_SETLIMITTEXT, 0x7FFFFFFE, 0);
    SendDlgItemMessageW(window, ID_OUTPUT, EM_SETLIMITTEXT, 32766, 0);
    SendDlgItemMessageW(window, ID_PROXY, EM_SETCUEBANNER, TRUE, reinterpret_cast<LPARAM>(L"http://host:port"));
    for (const wchar_t *n : {L"1", L"2", L"4", L"8", L"16", L"32"})
        SendDlgItemMessageW(window, ID_WORKERS, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(n));
    SendDlgItemMessageW(window, ID_WORKERS, CB_SETCURSEL, 2, 0);
    auto base = knownFolder(FOLDERID_Downloads);
    if (base.empty()) base = knownFolder(FOLDERID_Documents);
    if (!base.empty()) output = join(base, L"Hasil Sitemap");
    label(ID_OUTPUT, output);
    SendDlgItemMessageW(window, ID_PROGRESS, PBM_SETRANGE32, 0, 1000);
    ShowWindow(control(ID_ERRORS), SW_HIDE);
    refresh();
    SetFocus(control(ID_EDITOR));
}
void requestClose() {
    if (!scan) { EndDialog(window, 0); return; }
    if (!closing && MessageBoxW(window, L"Hentikan pemindaian dan tutup aplikasi?", L"Sitemap Bot",
                                MB_YESNO | MB_DEFBUTTON2 | MB_ICONQUESTION) == IDYES) {
        closing = true;
        stop();
    }
}
INT_PTR CALLBACK dialogProc(HWND h, UINT msg, WPARAM w, LPARAM) {
    try {
        if (msg == WM_INITDIALOG) { initialize(h); return FALSE; }
        if (msg == WM_CLOSE) { requestClose(); return TRUE; }
        if (msg == WM_TIMER && w == pollTimer) { poll(); return TRUE; }
        if (msg != WM_COMMAND) return FALSE;
        int id = LOWORD(w), event = HIWORD(w);
        switch (id) {
        case IDCANCEL: requestClose(); break;
        case ID_TYPED: case ID_FILE: refresh(); SetFocus(control(typed() ? ID_EDITOR : ID_PICK_FILE)); break;
        case ID_EDITOR: if (event == EN_CHANGE) refresh(); break;
        case ID_OUTPUT:
            if (event == EN_CHANGE) { output = value(ID_OUTPUT); refresh(); }
            break;
        case ID_PICK_FILE: {
            auto picked = pick(false);
            if (!picked.empty()) { input = std::move(picked); label(ID_FILE_NAME, input); refresh(); }
            break;
        }
        case ID_PICK_OUTPUT: {
            auto picked = pick(true);
            if (!picked.empty()) label(ID_OUTPUT, picked);
            break;
        }
        case ID_START: {
            auto folder = pastedFolder(output);
            if (!absolutePath(folder)) throw Failure{L"Masukkan path folder lengkap, misalnya C:\\Hasil Sitemap, atau pilih folder melalui Ubah."};
            if (folder != output) label(ID_OUTPUT, folder);
            start(); break;
        }
        case ID_STOP: stop(); break;
        case ID_MAPS: case ID_URLS: case ID_ERRORS: case ID_FOLDER: openResult(id); break;
        default: return FALSE;
        }
    } catch (const Failure &e) {
        warn(e.message);
    } catch (const std::exception &) {
        warn(L"Operasi tidak dapat diselesaikan. Periksa ruang disk dan memori yang tersedia.");
    }
    return TRUE;
}
} // namespace

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE, LPWSTR, int) {
    HRESULT hr = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE);
    if (FAILED(hr)) return 1;
    INITCOMMONCONTROLSEX common{sizeof(common), ICC_PROGRESS_CLASS | ICC_STANDARD_CLASSES};
    InitCommonControlsEx(&common);
    auto result = DialogBoxParamW(instance, MAKEINTRESOURCEW(ID_WINDOW), nullptr, dialogProc, 0);
    CoUninitialize();
    return result == -1 ? 1 : 0;
}
