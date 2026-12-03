static void crashWrite(HANDLE file, const char * text)
{
	DWORD written = 0;
	WriteFile(file, text, static_cast<DWORD>(strlen(text)), &written, nullptr);
}

// Diagnostic aid used by the auto-heros3 agent harness: an unhandled access violation
// kills the client, and the minidump alone does not tell which line dereferenced a bad
// pointer. This walks the faulting thread's stack with DbgHelp and writes function names
// and file:line into <exe>_crashinfo.txt, next to the minidump. It relies on the PDB that
// a RelWithDebInfo build drops next to the executable, so no symbol server is needed.
static void writeCrashStackToFile(EXCEPTION_POINTERS * exception)
{
	char modulePath[MAX_PATH + 1];
	if (GetModuleFileNameA(nullptr, modulePath, MAX_PATH) == 0)
		return;

	std::string txtPath = std::string(modulePath) + "_crashinfo.txt";
	HANDLE hFile = CreateFileA(txtPath.c_str(), GENERIC_WRITE, FILE_SHARE_READ, nullptr, CREATE_ALWAYS, 0, nullptr);
	if (hFile == INVALID_HANDLE_VALUE)
		return;

	char line[2048];
	PEXCEPTION_RECORD rec = exception->ExceptionRecord;
	if (rec->ExceptionCode == EXCEPTION_ACCESS_VIOLATION && rec->NumberParameters >= 2)
		snprintf(line, sizeof(line), "exception: ACCESS_VIOLATION %s at %p\r\n",
			rec->ExceptionInformation[0] == 1 ? "write" : "read",
			reinterpret_cast<void *>(rec->ExceptionInformation[1]));
	else
		snprintf(line, sizeof(line), "exception: code=0x%08x at %p\r\n",
			static_cast<unsigned>(rec->ExceptionCode), static_cast<void *>(rec->ExceptionAddress));
	crashWrite(hFile, line);

	snprintf(line, sizeof(line), "thread: %lu\r\n", static_cast<unsigned long>(GetCurrentThreadId()));
	crashWrite(hFile, line);

	HANDLE process = GetCurrentProcess();
	SymSetOptions(SYMOPT_LOAD_LINES | SYMOPT_UNDNAME | SYMOPT_DEFERRED_LOADS | SYMOPT_NO_PROMPTS);

	std::string searchPath(modulePath);
	const auto slashPos = searchPath.find_last_of("\\/");
	if (slashPos != std::string::npos)
		searchPath.resize(slashPos);

	if (!SymInitialize(process, searchPath.c_str(), TRUE))
	{
		snprintf(line, sizeof(line), "SymInitialize failed: %lu\r\n", static_cast<unsigned long>(GetLastError()));
		crashWrite(hFile, line);
		CloseHandle(hFile);
		return;
	}

	CONTEXT context = *exception->ContextRecord;
	STACKFRAME64 frame = {};
	frame.AddrPC.Offset = context.Rip;
	frame.AddrPC.Mode = AddrModeFlat;
	frame.AddrStack.Offset = context.Rsp;
	frame.AddrStack.Mode = AddrModeFlat;
	frame.AddrFrame.Offset = context.Rbp;
	frame.AddrFrame.Mode = AddrModeFlat;

	for (int depth = 0; depth < 100; ++depth)
	{
		char moduleName[MAX_PATH + 1] = "?";
		const DWORD64 moduleBase = SymGetModuleBase64(process, frame.AddrPC.Offset);
		if (moduleBase != 0)
		{
			char modPath[MAX_PATH + 1];
			if (GetModuleFileNameA(reinterpret_cast<HMODULE>(static_cast<uintptr_t>(moduleBase)), modPath, MAX_PATH) != 0)
			{
				const char * base = strrchr(modPath, '\\');
				snprintf(moduleName, sizeof(moduleName), "%s", base != nullptr ? base + 1 : modPath);
			}
		}

		char symbolName[600] = "";
		DWORD64 symbolOffset = 0;
		{
			char symBuffer[sizeof(SYMBOL_INFO) + 600] = {};
			auto * symbol = reinterpret_cast<SYMBOL_INFO *>(symBuffer);
			symbol->SizeOfStruct = sizeof(SYMBOL_INFO);
			symbol->MaxNameLen = 600;
			if (SymFromAddr(process, frame.AddrPC.Offset, &symbolOffset, symbol) != FALSE)
				snprintf(symbolName, sizeof(symbolName), "%s", symbol->Name);
		}

		IMAGEHLP_LINE64 lineInfo = {};
		lineInfo.SizeOfStruct = sizeof(lineInfo);
		DWORD lineOffset = 0;
		const bool haveLine = SymGetLineFromAddr64(process, frame.AddrPC.Offset, &lineOffset, &lineInfo) != FALSE;

		snprintf(line, sizeof(line), "#%02d %s+0x%llx %s+0x%llx\r\n", depth, moduleName,
			static_cast<unsigned long long>(moduleBase != 0 ? frame.AddrPC.Offset - moduleBase : frame.AddrPC.Offset),
			symbolName[0] != 0 ? symbolName : "<unknown>",
			static_cast<unsigned long long>(symbolOffset));
		crashWrite(hFile, line);

		if (haveLine)
		{
			snprintf(line, sizeof(line), "    at %s:%lu\r\n", lineInfo.FileName, static_cast<unsigned long>(lineInfo.LineNumber));
			crashWrite(hFile, line);
		}

		if (StackWalk64(IMAGE_FILE_MACHINE_AMD64, process, GetCurrentThread(), &frame, &context,
				nullptr, SymFunctionTableAccess64, SymGetModuleBase64, nullptr) == FALSE)
			break;
	}

	SymCleanup(process);
	CloseHandle(hFile);
}
