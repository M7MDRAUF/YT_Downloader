/*
 * YT Downloader.exe -- starts the app with the Python runtime shipped beside it.
 *
 * Runs   <folder>\runtime\pythonw.exe -E -s "<folder>\app\bootstrap.py" <arguments>
 * and exits. bootstrap.py prepares the app's own virtual environment and starts
 * the GUI from it (see that file for why the app is not a frozen executable).
 *
 * A native stub rather than another Python program: it starts instantly and
 * contains nothing that could go stale. windows/build_exe.py compiles it:
 *
 *   windres launcher.rc -O coff -o launcher.res
 *   gcc -municode -mwindows -Os -s launcher.c launcher.res -o "YT Downloader.exe"
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>

#define TITLE L"YouTube Downloader"
#define PATH_CHARS (MAX_PATH * 4)

static int fail(const wchar_t *what, const wchar_t *path)
{
    wchar_t text[PATH_CHARS * 2];
    _snwprintf(text, PATH_CHARS * 2 - 1,
               L"%ls\n\n%ls\n\nExtract the whole \"YT Downloader\" folder again "
               L"and start the program from inside it.",
               what, path);
    text[PATH_CHARS * 2 - 1] = L'\0';
    MessageBoxW(NULL, text, TITLE, MB_ICONERROR | MB_OK);
    return 1;
}

static int exists(const wchar_t *path)
{
    return GetFileAttributesW(path) != INVALID_FILE_ATTRIBUTES;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR arguments, int show)
{
    (void)instance;
    (void)previous;
    (void)show;

    wchar_t folder[PATH_CHARS];
    DWORD length = GetModuleFileNameW(NULL, folder, PATH_CHARS);
    if (length == 0 || length >= PATH_CHARS)
        return fail(L"Cannot find the program's own folder.", L"");
    wchar_t *slash = wcsrchr(folder, L'\\');
    if (slash != NULL)
        *slash = L'\0';

    wchar_t python[PATH_CHARS], script[PATH_CHARS];
    _snwprintf(python, PATH_CHARS - 1, L"%ls\\runtime\\pythonw.exe", folder);
    python[PATH_CHARS - 1] = L'\0';
    _snwprintf(script, PATH_CHARS - 1, L"%ls\\app\\bootstrap.py", folder);
    script[PATH_CHARS - 1] = L'\0';
    if (!exists(python))
        return fail(L"The bundled Python runtime is missing:", python);
    if (!exists(script))
        return fail(L"The program files are missing:", script);

    size_t size = wcslen(python) + wcslen(script) + wcslen(arguments) + 32;
    wchar_t *command = HeapAlloc(GetProcessHeap(), 0, size * sizeof(wchar_t));
    if (command == NULL)
        return fail(L"Out of memory.", L"");
    /* -E: ignore PYTHON* variables meant for some other Python on this machine.
       -s: nor add the user's site-packages to the bundled runtime. */
    _snwprintf(command, size - 1, L"\"%ls\" -E -s \"%ls\" %ls", python, script, arguments);
    command[size - 1] = L'\0';

    STARTUPINFOW startup;
    PROCESS_INFORMATION process;
    ZeroMemory(&startup, sizeof(startup));
    startup.cb = sizeof(startup);
    if (!CreateProcessW(python, command, NULL, NULL, FALSE, 0, NULL, folder, &startup, &process))
        return fail(L"Could not start the bundled Python runtime:", python);
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return 0;
}
