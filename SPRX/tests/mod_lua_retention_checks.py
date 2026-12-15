"""Exercise production rawfile retention across unmapping and failed allocation.

This verifies buffer ownership and hook routing, not HKS/game lifecycle behavior.
"""
from pathlib import Path
import os
import subprocess
import tempfile


def run(name, code):
    with tempfile.TemporaryDirectory(prefix=f"bo3-{name}-") as directory:
        source = Path(directory) / "fixture.cpp"
        binary = Path(directory) / "fixture"
        source.write_text(code, encoding="utf-8")
        for sanitizer in ("address,undefined", "thread"):
            sanitized = Path(directory) / ("fixture-" + sanitizer.replace(",", "-"))
            subprocess.run([os.environ.get("CXX", "g++"), "-std=c++20", "-Wall", "-Wextra", "-Werror",
                            "-O1", "-pthread", f"-fsanitize={sanitizer}", "-I", str(root),
                            str(source), "-o", str(sanitized)], check=True)
            subprocess.run([str(sanitized)], check=True, timeout=30)


root = Path(__file__).resolve().parents[1]


source = (root / "t7_lua.cpp").read_text(encoding="utf-8")
retention = source[source.index("struct RawFileAsset"):source.index("static const char* const k_graphicsDvars")]

# Asset-link filename ownership must never call unbounded strlen on a
# game-owned pointer after checking only its first four bytes.
maps_source = (root / "t7_maps.cpp").read_text(encoding="utf-8")
helper = maps_source[maps_source.index("static bool IsLuaUiFileName("):maps_source.index("static void NoteUiFile(")]
note_ui_file = maps_source[maps_source.index("static void NoteUiFile("):maps_source.index("static void RenameStackAsset(")]
assert "strlen(name)" not in note_ui_file
assert "nameAddress > UINTPTR_MAX - n" in helper
assert "RangeReadable(nameAddress + n, 1)" in helper
assert "n == sizeof(g_modUiFiles[0])" in helper
assert "IsLuaUiFileName(name, &n)" in note_ui_file

filename_fixture = r'''
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <sys/mman.h>
#include <unistd.h>
static char g_modUiFiles[1][96];
static uintptr_t readableBegin=0, readableEnd=0;
static bool RangeReadable(uintptr_t address,size_t bytes) {
    return address>=readableBegin && address<=readableEnd && bytes<=readableEnd-address;
}
static bool EqualsNoCase(const char* a,const char* b) {
    while(*a && *b) {
        const char x=(*a>='A'&&*a<='Z')?char(*a+32):*a;
        const char y=(*b>='A'&&*b<='Z')?char(*b+32):*b;
        if(x!=y) return false;
        ++a; ++b;
    }
    return *a==*b;
}
''' + helper + r'''
int main() {
    size_t length=0;
    char valid[96]="ui/test.lua";
    readableBegin=(uintptr_t)valid; readableEnd=readableBegin+sizeof(valid);
    assert(IsLuaUiFileName(valid,&length) && length==11);

    char wrongSuffix[96]="ui/test.txt";
    readableBegin=(uintptr_t)wrongSuffix; readableEnd=readableBegin+sizeof(wrongSuffix);
    assert(!IsLuaUiFileName(wrongSuffix,&length));

    char unterminated[96]; std::memset(unterminated,'x',sizeof(unterminated));
    readableBegin=(uintptr_t)unterminated; readableEnd=readableBegin+sizeof(unterminated);
    assert(!IsLuaUiFileName(unterminated,&length));

    const size_t page=(size_t)sysconf(_SC_PAGESIZE);
    char* memory=(char*)mmap(nullptr,page*2,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
    assert(memory!=MAP_FAILED);
    assert(mprotect(memory+page,page,PROT_NONE)==0);
    char* edge=memory+page-4;
    std::memcpy(edge,".lua",4);
    readableBegin=(uintptr_t)edge; readableEnd=readableBegin+4;
    // The fifth byte is on a PROT_NONE page; the validator must reject it
    // through RangeReadable without touching that byte.
    assert(!IsLuaUiFileName(edge,&length));
    assert(munmap(memory,page*2)==0);
    std::puts("PASS: Lua UI filename validation bounds reads, rejects missing terminators and stops at unreadable page edges");
}
'''
run("ui-filename-bounds", filename_fixture)
asset_name_helper = source[source.index("static bool CopyAssetName("):source.index("static uint64_t FindXAsset(")]
hook = source[source.index("static uint64_t FindXAsset("):source.index("static void AddPcUtil();")]
guard = source[source.index("bool T7Lua_PrepareModUiUnload()"):source.index("void T7Lua_RunShareVm(")]
fixture = r'''
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <cstdio>
#include <thread>
#include <vector>
#include <sys/mman.h>
static uintptr_t denied=0; static size_t deniedSize=0;
static bool failAllocation=false, active=true, activeModRetention=false;
static bool owned=true;
static bool RangeReadable(uintptr_t address,size_t bytes) {
    if(address<4096 || bytes>UINTPTR_MAX-address) return false;
    return !denied || address+bytes<=denied || address>=denied+deniedSize;
}
static std::atomic<unsigned> mappingCalls{0};
static int sceKernelMmap(int,size_t bytes,int,int,int,int,void** output) {
    ++mappingCalls;
    if(failAllocation) return -1;
    *output=mmap(nullptr,bytes,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
    if(*output==MAP_FAILED) { *output=nullptr; return -1; }
    return 0;
}
static void T7Log_Write(const char*,...) {}
static std::atomic<unsigned> g_retentionSleepCalls{0};
static void sceKernelUsleep(int) { g_retentionSleepCalls.fetch_add(1); std::this_thread::yield(); }

#include "lua_retention_arena.hpp"
#include "lua_retention_gate.hpp"
#include "t7_lua_failure.hpp"
#include "t7_lua_ownership.hpp"
static T7LuaOwnership::Index ownership;
namespace T7Lua {
#define malloc BO3_RETENTION_MUST_NOT_USE_LIBC_HEAP
''' + retention + r'''
#undef malloc
}
''' + guard + r'''
namespace T7Lua {
using Passthrough_t=uint64_t (*)(uint64_t,uint64_t,uint64_t,uint64_t,uint64_t,uint64_t,
                               double,double,double,double,double,double,double,double);
static uintptr_t g_base=1; constexpr uintptr_t kExecFindReturn=0;
constexpr int kRawFileType=47;
static RawFileAsset* nativeFile=nullptr;
static uint64_t NativeFind(uint64_t,uint64_t,uint64_t,uint64_t,uint64_t,uint64_t,
                           double,double,double,double,double,double,double,double) {
    return reinterpret_cast<uint64_t>(nativeFile);
}
static void* g_findAssetOriginal=reinterpret_cast<void*>(&NativeFind);
static bool T7Maps_NeedsLuaRetention(const char* name) { return T7LuaOwnership::ShouldRetainLua(true, activeModRetention, active, owned && ownership.MayContain(name)); }
static void T7Log_LuiFile(const char*) {}
static void T7Log_LuiBuffer(const char*,uintptr_t) {}
static const RawFileAsset* LuiFileFor(const char*) { return nullptr; }
static const RawFileAsset* LuiExtraFor(const char*) { return nullptr; }
static bool LuaMissing(uint64_t raw) { return !raw; }
''' + asset_name_helper + hook + r'''
}
int main() {
    using namespace T7Lua;
    char* mapped=static_cast<char*>(mmap(nullptr,4096,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0));
    assert(mapped!=MAP_FAILED);
    std::strcpy(mapped,"ui/test.lua");
    std::memcpy(mapped+256,"\x1bLuaQ",5);
    RawFileAsset raw{mapped,64,17,mapped+256};
    nativeFile=&raw;
    ownership.Mark("ui/test.lua");
    const auto find=[&](int type=47){return FindXAsset(type,reinterpret_cast<uint64_t>(mapped),0,0,0,0,0,0,0,0,0,0,0,0);};
    active=false; assert(find()==reinterpret_cast<uint64_t>(&raw));
    active=true; assert(find(1)==reinterpret_cast<uint64_t>(&raw));
    owned=false; assert(find()==reinterpret_cast<uint64_t>(&raw));
    // Initial mod-zone/stack transition must retain before the ownership index
    // is published and even while the loaded-mod count still says "disabled".
    active=false; activeModRetention=true; assert(find()!=reinterpret_cast<uint64_t>(&raw));
    activeModRetention=false; active=true; owned=true;
    auto saved=reinterpret_cast<const RawFileAsset*>(find());
    assert(saved!=&raw && saved->buffer!=raw.buffer && saved->name!=raw.name);
    assert(saved->length==64 && saved->padding==17 && reinterpret_cast<uintptr_t>(saved->buffer)%16==0);
    const auto bytes=g_retainedLuaBytes.load();
    const auto mappedBytes=g_retainedLuaMapped.load();
    assert(mappedBytes==256u*1024u && mappingCalls==1);
    for(int i=0;i<1000;++i) assert(find()==reinterpret_cast<uint64_t>(saved));
    assert(g_retainedLuaBytes==bytes && g_retainedLuaCount==1);
    assert(g_retainedLuaMapped==mappedBytes && mappingCalls==1);
    assert(T7Lua_PrepareModUiUnload());
    // The original zone's name and bytecode are now genuinely inaccessible.
    denied=reinterpret_cast<uintptr_t>(mapped); deniedSize=4096;
    assert(munmap(mapped,4096)==0);
    assert(std::strcmp(saved->name,"ui/test.lua")==0 && std::memcmp(saved->buffer,"\x1bLuaQ",5)==0);
    denied=0;
    // Exercise the real RetainModLua() entry with a genuinely unmapped source
    // pointer. The gate must reject before RangeReadable/header/buffer access.
    const auto closedGateResult = RetainModLua("ui/closed.lua", reinterpret_cast<uint64_t>(mapped));
    assert(closedGateResult != reinterpret_cast<uint64_t>(mapped));
    assert(reinterpret_cast<const RawFileAsset*>(closedGateResult)->buffer ==
           reinterpret_cast<const char*>(kLuaRetentionFailure));
    T7Lua_ResumeModUiRetention();
    {
        LuaRetentionGate::Scope held(T7Lua::g_modLuaRetentionGate);
        assert(held);
        assert(!T7Lua_PrepareModUiUnload()); // A held source reader forces the bounded timeout.
        assert(!T7Lua::g_modLuaRetentionGate.IsClosed()); // Timeout must reopen the gate.
    }

    char chunk[64]={}; std::memcpy(chunk,"\x1bLuaQ",5);
    RawFileAsset replacement{"ui/test.lua",64,17,chunk};
    assert(RetainModLua("ui/test.lua",reinterpret_cast<uint64_t>(&replacement))==reinterpret_cast<uint64_t>(saved));
    chunk[20]=42;
    auto changed=reinterpret_cast<const RawFileAsset*>(RetainModLua("ui/test.lua",reinterpret_cast<uint64_t>(&replacement)));
    assert(changed!=saved && changed->buffer[20]==42 && saved->buffer[20]==0);
    assert(g_retainedLuaCount==2); // New bytes at a reused source address remain distinct.
    std::atomic<bool> start{false}; std::vector<std::thread> workers;
    for(int i=0;i<12;++i) workers.emplace_back([&]{
        while(!start.load()) std::this_thread::yield();
        for(int j=0;j<100;++j) RetainModLua("ui/parallel.lua",reinterpret_cast<uint64_t>(&replacement));
    });
    start=true; for(auto& thread:workers) thread.join();
    assert(g_retainedLuaCount==3);
    // Distinct mod assets with identical bytecode must share immutable bytes,
    // while their lookup headers and names remain independent.
    const size_t beforeAliasBytes=g_retainedLuaBytes.load();
    const auto alias=reinterpret_cast<const RawFileAsset*>(
        RetainModLua("ui/alias.lua",reinterpret_cast<uint64_t>(&replacement)));
    assert(alias!=changed && alias->buffer==changed->buffer);
    assert(std::strcmp(alias->name,"ui/alias.lua")==0);
    assert(std::strcmp(changed->name,"ui/test.lua")==0);
    assert(alias->length==changed->length && alias->padding==replacement.padding);
    assert(g_retainedLuaCount==4);
    assert(g_retainedLuaBytes.load()-beforeAliasBytes<sizeof(RetainedLuaFile)+128);
    assert(RetainModLua("ui/alias.lua",reinterpret_cast<uint64_t>(&replacement))==reinterpret_cast<uint64_t>(alias));
    // A different revision of the same name must not replace old bytecode.
    char changedAgain[64]={};
    std::memcpy(changedAgain,chunk,sizeof(changedAgain)); changedAgain[21]=57;
    RawFileAsset revision{"ui/alias.lua",64,17,changedAgain};
    const auto newer=reinterpret_cast<const RawFileAsset*>(
        RetainModLua("ui/alias.lua",reinterpret_cast<uint64_t>(&revision)));
    assert(newer!=alias && newer->buffer!=alias->buffer && newer->buffer[21]==57);
    assert(alias->buffer[21]==0 && changed->buffer[21]==0);
    assert(g_retainedLuaCount==5);
    // Mod-disabled lookup must continue to return the native stock rawfile.
    active=false; activeModRetention=false;
    nativeFile=&revision;
    assert(FindXAsset(47,reinterpret_cast<uint64_t>(revision.name),0,0,0,0,0,0,0,0,0,0,0,0)
           ==reinterpret_cast<uint64_t>(&revision));
    active=true;
    nativeFile=&raw;
    RawFileAsset text{"ui/source.lua",20,0,"return 'plain source'"};
    assert(RetainModLua(text.name,reinterpret_cast<uint64_t>(&text))==reinterpret_cast<uint64_t>(&text));
    RawFileAsset shortText{"ui/short.lua",2,0,"--"};
    assert(RetainModLua(shortText.name,reinterpret_cast<uint64_t>(&shortText))==reinterpret_cast<uint64_t>(&shortText));
    assert(g_retainedLuaFailures==1); // Only the deliberate closed-gate rejection so far.

    failAllocation=true;
    // Exhaust the existing arena through the real allocator, keeping accounting valid.
    const auto initialTail=g_retainedLuaBlocks->size-g_retainedLuaBlocks->used;
    assert(initialTail && AllocateRetainedLua(initialTail));
    assert(g_retainedLuaBlocks->used==g_retainedLuaBlocks->size);
    assert(RetainModLua("ui/fail.lua",reinterpret_cast<uint64_t>(&replacement))!=reinterpret_cast<uint64_t>(&replacement));
    assert(T7Lua_PrepareModUiUnload());
    assert(!T7Lua_PrepareModUiUnload()); // A second transition cannot share the closed gate.
    RawFileAsset core{"ui/LUI/LUI.lua",64,0,chunk};
    nativeFile=&core;
    auto coreResult=FindXAsset(47,reinterpret_cast<uint64_t>(core.name),0,0,0,0,0,0,0,0,0,0,0,0);
    assert(coreResult==reinterpret_cast<uint64_t>(&core)); // Failed mod allocation cannot reject stock recovery UI.
    T7Lua_ResumeModUiRetention();
    failAllocation=false;
    auto retry=reinterpret_cast<const RawFileAsset*>(RetainModLua("ui/fail.lua",reinterpret_cast<uint64_t>(&replacement)));
    assert(retry->buffer!=reinterpret_cast<const char*>(kLuaRetentionFailure));
    assert(retry->buffer[20]==42 && T7Lua_PrepareModUiUnload());
    T7Lua_ResumeModUiRetention();
    const auto used=g_retainedLuaBytes.load(); g_retainedLuaBytes=kRetainedLuaBudget;
    assert(RetainModLua("ui/budget.lua",reinterpret_cast<uint64_t>(&replacement))!=reinterpret_cast<uint64_t>(&replacement));
    g_retainedLuaBytes=used;
    const auto realMapped=g_retainedLuaMapped.load();
    g_retainedLuaMapped=kRetainedLuaBudget;
    const auto beforeCalls=mappingCalls.load();
    // A mapping cap forbids new mappings, not reuse of already mapped space.
    assert(AllocateRetainedLua(16));
    assert(mappingCalls==beforeCalls);
    const auto remainingTail=g_retainedLuaBlocks->size-g_retainedLuaBlocks->used;
    assert(remainingTail && AllocateRetainedLua(remainingTail));
    assert(g_retainedLuaBlocks->used==g_retainedLuaBlocks->size);
    assert(RetainModLua("ui/mapped-budget.lua",reinterpret_cast<uint64_t>(&replacement))!=reinterpret_cast<uint64_t>(&replacement));
    assert(mappingCalls==beforeCalls); // Refuse before making an over-budget map.
    g_retainedLuaMapped=realMapped;
    RawFileAsset oversized{"ui/oversized.lua",INT32_MAX,0,chunk};
    assert(RetainModLua(oversized.name,reinterpret_cast<uint64_t>(&oversized))!=reinterpret_cast<uint64_t>(&oversized));
    // A contending loader worker must fail closed immediately, without
    // clearing another worker's lock, allocating from the arena or publishing
    // a borrowed source buffer.
    const auto beforeBusyCount = g_retainedLuaCount.load();
    const auto beforeBusyBytes = g_retainedLuaBytes.load();
    const auto beforeBusyMapped = g_retainedLuaMapped.load();
    const auto beforeBusyMaps = mappingCalls.load();
    const auto beforeBusyFailures = g_retainedLuaFailures.load();
    const auto beforeBusySleeps = g_retentionSleepCalls.load();
    g_retainedLuaLock.test_and_set(std::memory_order_acquire);
    const auto busy = reinterpret_cast<const RawFileAsset*>(
        RetainModLua("ui/busy.lua", reinterpret_cast<uint64_t>(&replacement)));
    assert(busy && busy->buffer == reinterpret_cast<const char*>(kLuaRetentionFailure));
    assert(g_retainedLuaCount.load() == beforeBusyCount);
    assert(g_retainedLuaBytes.load() == beforeBusyBytes);
    assert(g_retainedLuaMapped.load() == beforeBusyMapped && mappingCalls.load() == beforeBusyMaps);
    assert(g_retainedLuaFailures.load() == beforeBusyFailures + 1);
    assert(g_retentionSleepCalls.load() - beforeBusySleeps == 199);
    const bool otherWorkerStillOwnsLock = g_retainedLuaLock.test_and_set(std::memory_order_acquire);
    assert(otherWorkerStillOwnsLock);
    g_retainedLuaLock.clear(std::memory_order_release);

    // Force two new blocks, leave a 64-byte tail only in the older one, and
    // prove the actual allocator reuses it without another kernel mapping.
    assert(AllocateRetainedLua(16));
    auto* older=g_retainedLuaBlocks;
    const auto tail=older->size-older->used;
    assert(tail>64 && AllocateRetainedLua(tail-64));
    const auto olderUsed=older->used;
    assert(AllocateRetainedLua(128));
    auto* newest=g_retainedLuaBlocks;
    assert(newest!=older && newest->next==older);
    const auto newestTail=newest->size-newest->used;
    assert(newestTail && AllocateRetainedLua(newestTail));
    const auto mapsBeforeReuse=mappingCalls.load();
    const auto mappedBeforeReuse=g_retainedLuaMapped.load();
    assert(AllocateRetainedLua(64)==reinterpret_cast<char*>(older)+olderUsed);
    assert(older->used==older->size && newest->used==newest->size);
    assert(mappingCalls==mapsBeforeReuse && g_retainedLuaMapped==mappedBeforeReuse);
    assert(g_retainedLuaReusableBytes.load()==0);

    g_retainedLua=nullptr;
    while(g_retainedLuaBlocks) {
        auto block=g_retainedLuaBlocks; auto next=block->next;
        const auto size=block->size; assert(munmap(block,size)==0); g_retainedLuaBlocks=next;
    }
    std::puts("PASS: dedicated arena without libc allocations, mapped-byte budget, hook pass-through, source unmap, dedup/version/concurrency and failed chunks rejected without blocking unload");
}
'''
with tempfile.TemporaryDirectory(prefix="bo3-mod-lua-retention-") as directory:
    cpp, binary = Path(directory) / "check.cpp", Path(directory) / "check"
    cpp.write_text(fixture, encoding="utf-8")
    subprocess.run([os.environ.get("CXX", "g++"), "-std=c++20", "-Wall", "-Wextra", "-Werror",
                    "-fsanitize=address,undefined", "-pthread", "-I", str(root), str(cpp), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True, timeout=30)
