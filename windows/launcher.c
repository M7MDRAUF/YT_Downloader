/*
 * YT Downloader.exe -- starts the app with the Python runtime shipped beside it.
 *
 * Runs   <folder>\runtime\pythonw.exe -E -s -X utf8 -X faulthandler
 *            "<folder>\app\bootstrap.py" <arguments>
 * and waits for it. bootstrap.py prepares the app's own virtual environment,
 * starts the GUI from it and exits (see that file for why the app is not a
 * frozen executable).
 *
 * pythonw has no console, so what it prints goes to
 * %APPDATA%\YT_Downloader\bootstrap.log. If it exits with anything but 0 or
 * EXIT_REPORTED -- Python itself could not start, or bootstrap.py crashed --
 * this shows the end of that log: a start must never fail silently. (The
 * app's own errors, once bootstrap.py has handed over, are launcher.py's.)
 *
 * A native stub rather than another Python program: it starts instantly and
 * contains nothing that could go stale. windows/build_exe.py compiles it:
 *
 *   windres launcher.rc -O coff -o launcher.res
 *   gcc -municode -mwindows -Os -s -static launcher.c launcher.res -o launcher.exe
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <string.h>
#include <wchar.h>

#define TITLE L"YouTube Downloader"
#define PATH_CHARS (MAX_PATH * 4)
#define TEXT_CHARS (PATH_CHARS * 3)
/* How much of the log's end to show: the last lines of a traceback. */
#define TAIL_BYTES 1500
#define TAIL_LINES 12
/* bootstrap.py failed and has said why already (bootstrap.EXIT_REPORTED). */
#define EXIT_REPORTED 64
#define REMEDY L"Extract the whole \"YT Downloader\" folder again and start the program " \
               L"from inside it. If your antivirus quarantined any of its files, restore " \
               L"them or allow the folder."

static void trim_end(wchar_t *text)
{
    size_t length = wcslen(text);
    while (length > 0 && wcschr(L" \t\r\n", text[length - 1]) != NULL)
        text[--length] = L'\0';
}

/* *what* and *path*, what Windows says about *error* (0: nothing), and the remedy. */
static int fail(const wchar_t *what, const wchar_t *path, DWORD error)
{
    wchar_t reason[600] = L"";
    if (error != 0) {
        wchar_t system[512] = L"";
        FormatMessageW(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS, NULL, error, 0,
                       system, 512, NULL);
        trim_end(system);
        if (system[0] == L'\0')
            _snwprintf(reason, 599, L"\n\nWindows error %lu.", error);
        else
            _snwprintf(reason, 599, L"\n\n%ls (error %lu)", system, error);
        reason[599] = L'\0';
    }
    wchar_t text[TEXT_CHARS];
    _snwprintf(text, TEXT_CHARS - 1, L"%ls\n\n%ls%ls\n\n%ls", what, path, reason, REMEDY);
    text[TEXT_CHARS - 1] = L'\0';
    MessageBoxW(NULL, text, TITLE, MB_ICONERROR | MB_OK);
    return 1;
}

static int exists(const wchar_t *path)
{
    return GetFileAttributesW(path) != INVALID_FILE_ATTRIBUTES;
}

/* %APPDATA%\YT_Downloader\bootstrap.log, beside the app's other logs (config.DATA_DIR). */
static BOOL log_path(wchar_t *path)
{
    DWORD length = GetEnvironmentVariableW(L"APPDATA", path, PATH_CHARS);
    if (length == 0 || length >= PATH_CHARS - 32)
        return FALSE;
    wcscat(path, L"\\YT_Downloader");
    CreateDirectoryW(path, NULL); /* there already, but for the very first start */
    wcscat(path, L"\\bootstrap.log");
    return TRUE;
}

static HANDLE open_log(const wchar_t *path)
{
    SECURITY_ATTRIBUTES inheritable = {sizeof(inheritable), NULL, TRUE};
    return CreateFileW(path, GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                       &inheritable, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
}

/* The last lines of the log (UTF-8); empty if there are none. */
static void read_tail(const wchar_t *path, wchar_t *tail, int tail_chars)
{
    char bytes[TAIL_BYTES + 1];
    DWORD count = 0;
    BOOL cut = FALSE;
    tail[0] = L'\0';
    HANDLE file = CreateFileW(path, GENERIC_READ,
                              FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL,
                              OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE)
        return;
    LARGE_INTEGER size, start;
    if (GetFileSizeEx(file, &size)) {
        start.QuadPart = size.QuadPart > TAIL_BYTES ? size.QuadPart - TAIL_BYTES : 0;
        cut = start.QuadPart > 0;
        if (!SetFilePointerEx(file, start, NULL, FILE_BEGIN) ||
            !ReadFile(file, bytes, TAIL_BYTES, &count, NULL))
            count = 0;
    }
    CloseHandle(file);
    bytes[count] = '\0';
    char *text = bytes;
    if (cut) {
        char *newline = strchr(bytes, '\n');
        if (newline != NULL)
            text = newline + 1;
    }
    if (MultiByteToWideChar(CP_UTF8, 0, text, -1, tail, tail_chars) == 0)
        tail[0] = L'\0';
    trim_end(tail);
    int lines = 0;
    for (size_t i = wcslen(tail); i > 0; i--) {
        if (tail[i - 1] == L'\n' && ++lines == TAIL_LINES) {
            memmove(tail, tail + i, (wcslen(tail + i) + 1) * sizeof(wchar_t));
            break;
        }
    }
}

/* The bootstrap stopped with *code* without saying why: show what it printed. */
static int report_exit(DWORD code, const wchar_t *log)
{
    wchar_t tail[TAIL_BYTES + 1] = L"";
    if (log != NULL)
        read_tail(log, tail, TAIL_BYTES + 1);
    wchar_t number[16];
    if (code < 0x10000)
        _snwprintf(number, 15, L"%lu", code);
    else /* a crash: NTSTATUS codes are looked up in hex */
        _snwprintf(number, 15, L"0x%08lX", code);
    number[15] = L'\0';
    wchar_t text[TEXT_CHARS];
    _snwprintf(text, TEXT_CHARS - 1,
               L"YouTube Downloader could not start: its Python runtime stopped with exit "
               L"code %ls.%ls%ls%ls%ls\n\n%ls",
               number, tail[0] != L'\0' ? L"\n\n" : L"", tail,
               log != NULL ? L"\n\nThe full log is at:\n" : L"", log != NULL ? log : L"", REMEDY);
    text[TEXT_CHARS - 1] = L'\0';
    MessageBoxW(NULL, text, TITLE, MB_ICONERROR | MB_OK);
    return 1;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR arguments, int show)
{
    (void)instance;
    (void)previous;
    (void)show;

    wchar_t folder[PATH_CHARS];
    DWORD length = GetModuleFileNameW(NULL, folder, PATH_CHARS);
    if (length == 0 || length >= PATH_CHARS)
        return fail(L"Cannot find the program's own folder.", L"", GetLastError());
    wchar_t *slash = wcsrchr(folder, L'\\');
    if (slash != NULL)
        *slash = L'\0';

    wchar_t python[PATH_CHARS], script[PATH_CHARS];
    _snwprintf(python, PATH_CHARS - 1, L"%ls\\runtime\\pythonw.exe", folder);
    python[PATH_CHARS - 1] = L'\0';
    _snwprintf(script, PATH_CHARS - 1, L"%ls\\app\\bootstrap.py", folder);
    script[PATH_CHARS - 1] = L'\0';
    if (!exists(python))
        return fail(L"The bundled Python runtime is missing:", python, 0);
    if (!exists(script))
        return fail(L"The program files are missing:", script, 0);

    size_t size = wcslen(python) + wcslen(script) + wcslen(arguments) + 64;
    wchar_t *command = HeapAlloc(GetProcessHeap(), 0, size * sizeof(wchar_t));
    if (command == NULL)
        return fail(L"Out of memory.", L"", 0);
    /* -E: ignore PYTHON* variables meant for some other Python on this machine.
       -s: nor add the user's site-packages to the bundled runtime.
       -X utf8: write the log in UTF-8, whatever the system's code page.
       -X faulthandler: a native crash still leaves a Python traceback there. */
    _snwprintf(command, size - 1, L"\"%ls\" -E -s -X utf8 -X faulthandler \"%ls\" %ls",
               python, script, arguments);
    command[size - 1] = L'\0';

    wchar_t log[PATH_CHARS];
    HANDLE output = log_path(log) ? open_log(log) : INVALID_HANDLE_VALUE;
    BOOL logging = output != INVALID_HANDLE_VALUE;

    STARTUPINFOW startup;
    PROCESS_INFORMATION process;
    ZeroMemory(&startup, sizeof(startup));
    startup.cb = sizeof(startup);
    if (logging) {
        startup.dwFlags = STARTF_USESTDHANDLES;
        startup.hStdOutput = output;
        startup.hStdError = output;
    }
    BOOL started = CreateProcessW(python, command, NULL, NULL, logging, 0, NULL, folder, &startup,
                                  &process);
    DWORD error = GetLastError();
    if (logging)
        CloseHandle(output);
    if (!started)
        return fail(L"Could not start the bundled Python runtime:", python, error);
    CloseHandle(process.hThread);

    /* Seconds on a first start, a moment after that; the GUI it starts outlives it. */
    DWORD code = 0;
    WaitForSingleObject(process.hProcess, INFINITE);
    if (!GetExitCodeProcess(process.hProcess, &code))
        code = 0;
    CloseHandle(process.hProcess);
    if (code == 0 || code == EXIT_REPORTED)
        return 0;
    return report_exit(code, logging ? log : NULL);
}
