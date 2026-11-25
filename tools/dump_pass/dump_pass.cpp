//===----------------------------------------------------------------------===//
// dump_pass.cpp -- dump each function at a PassBuilder extension point,
// by default the Peephole EP the link-time matcher (SouperCombinePass)
// runs at: each function's state after the FPM prefix passes
// (SROA/EarlyCSE/InstCombine/...) and before the matcher. The generated
// matcher pipeline may run DCE at this point too, so the dump is not
// necessarily the matcher's exact input.
//
// Why per-function files: the Peephole EP fires inside a
// FunctionPassManager that a module-to-function adaptor executes once per
// function. A whole-module snapshot taken when the round's FIRST function
// reaches the EP shows every other function still in its FPM-entry
// (pre-prefix) state -- shapes that InstCombine rewrites before the
// matcher ever sees them (LiteOS tcp_receive: the `add(x, ~y); icmp sgt
// .., -1` shape exists only in the entry state; the matcher's
// post-InstCombine view is `sub y, x; icmp slt .., 0`, and a rule
// harvested from the entry state can never fire). Each function reaches
// the extension point at a different instant, so no single whole-module
// file can represent all those states.
//
// Extraction: each dump is a CloneModule copy of the module in which the
// dumped function alone keeps its definition. The ShouldCloneDefinition
// predicate lowers every non-target definition to an external
// declaration: sibling functions drop their bodies (and their local
// linkage and personality), globals drop their initializers, and
// aliases become plain external symbols (an alias cannot act as a
// declaration). Ifuncs are kept whole with their resolver bodies: LLVM
// 16+ clones ifuncs unconditionally and an ifunc whose resolver is a
// declaration would not verify, while LLVM 15's CloneModule predates
// ifunc support and silently drops them -- the extractor recreates any
// missing ifunc by hand. Because a dropped global initializer is never
// mapped, a global blockaddress cannot reference a removed function
// body -- the failure mode the old cached-skeleton rendering could hit.
// Blockaddresses inside the dumped function (computed-goto label
// addresses) remap to the cloned body's blocks. The live module is
// never touched; the dumper is byte-transparent.
//
// File names are the SHA-256 of the rendered module text, with a numeric
// suffix if different content already occupies that name. Identical text
// (across EP rounds or partitions) is stored once. A provenance comment
// names the first EP round and module (not part of the hashed content).
// Complete files are published atomically, including across linker
// processes sharing the output directory.
//
// Preferred build: tools/dump_pass/CMakeLists.txt (selects LLVM, dump
// directory and extension point; see AGENTS.md).
//
// Manual build (workspace LLVM install; the extension point and the dump
// directory are mandatory, no defaults:
//   -DDUMP_PASS_EP_PEEPHOLE=1 -DDUMP_PASS_DEFAULT_DIR="/tmp/ep-dumps"):
//   B=<install>/bin
//   $B/clang++ -std=c++17 -fPIC -shared $($B/llvm-config --cxxflags)
//       -DDUMP_PASS_EP_PEEPHOLE=1
//       -DDUMP_PASS_DEFAULT_DIR="/tmp/ep-dumps"
//       tools/dump_pass/dump_pass.cpp -o DumpPass.so
//       $($B/llvm-config --ldflags --libs core passes support
//       --system-libs)
//
// Config: the output directory comes from the DUMP_PASS_DIR environment
// variable; when unset, the compile-time default DUMP_PASS_DEFAULT_DIR
// applies (mandatory, no fallback). ld.lld cannot take the path on its
// own command line: it parses -mllvm options BEFORE loading pass
// plugins, so any plugin cl::opt aborts lld with "Unknown command line
// argument".
//
// Run:
//   DUMP_PASS_DIR=/tmp/ep-dumps ld.lld @response.txt
//       --lto-newpm-passes='lto<Oz>' --load-pass-plugin=DumpPass.so
// Hardcoded fallback for build environments where an env var per link is
// awkward -- bake it when building the .so:
//   clang++ ... -DDUMP_PASS_DEFAULT_DIR="/tmp/ep-dumps" ... dump_pass.cpp
//
// Partitions with no live functions never run the FPM and dump nothing.
// Loading DumpPass.so BEFORE SouperCombine.so puts each function's dump
// ahead of the generated matcher's passes in the same round (callback
// order follows load order).
//===----------------------------------------------------------------------===//

#include <atomic>
#include <cctype>
#include <cstdint>
#include <cstdlib>
#include <limits>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <system_error>

// <cstdint> must precede every LLVM header: LLVM 15's ADT headers use
// uint64_t and uint32_t without including <cstdint> themselves.
#include "llvm/Config/llvm-config.h"

#include "llvm/ADT/SmallPtrSet.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/ADT/StringRef.h"
#include "llvm/ADT/Twine.h"
#include "llvm/Analysis/CGSCCPassManager.h"
#include "llvm/IR/Function.h"
#include "llvm/IR/GlobalValue.h"
#include "llvm/IR/Module.h"
#include "llvm/IR/PassManager.h"
#include "llvm/Passes/PassBuilder.h"
// PassPlugin.h moved from llvm/Passes/ to llvm/Plugins/ in LLVM 20.
#if __has_include("llvm/Plugins/PassPlugin.h")
#include "llvm/Plugins/PassPlugin.h"
#else
#include "llvm/Passes/PassPlugin.h"
#endif
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/SHA256.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/Transforms/Utils/Cloning.h"
#include "llvm/Transforms/Utils/ValueMapper.h"

using namespace llvm;

namespace {

// The dump directory is mandatory, like the extension point: no silent
// default destination. CMake bakes it via -DDUMP_PASS_DIR=<path>.
#ifndef DUMP_PASS_DEFAULT_DIR
#error "DUMP_PASS_DEFAULT_DIR is not defined: bake it explicitly (-DDUMP_PASS_DEFAULT_DIR=\"/tmp/ep-dumps\") or build via CMake with -DDUMP_PASS_DIR=<path>"
#endif

std::string dumpDir() {
  if (const char *Env = getenv("DUMP_PASS_DIR"))
    return Env;
  return DUMP_PASS_DEFAULT_DIR;
}

std::atomic<bool> DumpFailed{false};
std::mutex RoundMu;
// Round counter, keyed by module NAME, never Module*: the ThinLTO backend
// frees finished partition modules while sibling threads allocate new ones,
// so Module* addresses are recycled mid-link and a pointer-keyed map made
// fresh modules inherit dead modules' round numbers.
std::map<std::string, unsigned> Rounds;

std::string sanitize(StringRef Name) {
  std::string Out;
  for (char C : Name) {
    if (isalnum(static_cast<unsigned char>(C)) || C == '_' || C == '.' ||
        C == '-' || C == '@' || C == '=' || C == '+')
      Out.push_back(C);
    else
      Out.push_back('_');
  }
  if (Out.empty())
    Out = "<anon>";
  return Out;
}

static void dumpError(StringRef Action, StringRef Path, std::error_code EC) {
  DumpFailed = true;
  errs() << "dump_pass: " << Action << " " << Path << ": " << EC.message()
         << " -- further dumps disabled\n";
}

static bool sameDump(StringRef Text, StringRef Buf) {
  auto Parts = Text.split('\n');
  // StringRef::starts_with appeared in LLVM 18; LLVM 15..17 spell it
  // startswith.
#if LLVM_VERSION_MAJOR >= 18
  return Parts.first.starts_with("; dump_pass: ") && Parts.second == Buf;
#else
  return Parts.first.startswith("; dump_pass: ") && Parts.second == Buf;
#endif
}

static void writeDump(StringRef Dir, StringRef Buf, unsigned Round,
                      StringRef ModName) {
  SHA256 Hasher;
  Hasher.update(Buf);
  std::string Hash = toHex(Hasher.final(), /*LowerCase=*/true);

  std::string PrimaryPath = (Twine(Dir) + "/" + Hash + ".ll").str();
  auto Existing = MemoryBuffer::getFile(PrimaryPath, /*IsText=*/false,
                                        /*RequiresNullTerminator=*/false,
                                        /*IsVolatile=*/true);
  if (Existing && sameDump((*Existing)->getBuffer(), Buf))
    return;
  if (!Existing && Existing.getError() != std::errc::no_such_file_or_directory) {
    dumpError("cannot read existing dump", PrimaryPath, Existing.getError());
    return;
  }

  // The temporary file is in the destination directory so its hard link can
  // be published atomically without replacing an existing dump.
  SmallString<128> TempPath;
  int FD;
  if (std::error_code EC = sys::fs::createUniqueFile(
          Twine(Dir) + "/.dump-pass-%%%%%%%%.tmp", FD, TempPath)) {
    dumpError("cannot create temporary file in", Dir, EC);
    return;
  }

  auto RemoveTemp = [&] {
    if (std::error_code EC = sys::fs::remove(TempPath))
      dumpError("cannot remove temporary file", TempPath, EC);
  };
  {
    raw_fd_ostream Out(FD, /*shouldClose=*/true);
    Out << "; dump_pass: r" << Round << " " << ModName << "\n" << Buf;
    Out.close();
    if (Out.has_error()) {
      std::error_code EC = Out.error();
      Out.clear_error();
      dumpError("cannot write temporary file", TempPath, EC);
      RemoveTemp();
      return;
    }
  }

  for (uint64_t Suffix = 0;; ++Suffix) {
    std::string Path = (Twine(Dir) + "/" + Hash +
                        (Suffix == 0 ? Twine("") : Twine("-") + Twine(Suffix)) +
                        ".ll")
                           .str();
    std::error_code EC = sys::fs::create_hard_link(TempPath, Path);
    if (!EC)
      break;
    if (EC != std::errc::file_exists) {
      dumpError("cannot publish", Path, EC);
      break;
    }

    auto Published = MemoryBuffer::getFile(Path, /*IsText=*/false,
                                           /*RequiresNullTerminator=*/false,
                                           /*IsVolatile=*/true);
    if (!Published) {
      dumpError("cannot read existing dump", Path, Published.getError());
      break;
    }
    if (sameDump((*Published)->getBuffer(), Buf))
      break;

    errs() << "dump_pass: different content already exists at " << Path
           << "; preserving both dumps\n";
    if (Suffix == std::numeric_limits<uint64_t>::max()) {
      dumpError("cannot allocate a collision name for", Path,
                std::make_error_code(std::errc::value_too_large));
      break;
    }
  }
  RemoveTemp();
}

// One instance per pipeline build (per EP invocation). Every function
// visiting the EP point dumps its own view; the round number is assigned
// lazily from the per-module-name counter the first time this instance
// runs.
struct DumpFunctionAtEPPass : PassInfoMixin<DumpFunctionAtEPPass> {
  std::optional<unsigned> Round;

  PreservedAnalyses run(Function &F, FunctionAnalysisManager &) {
    std::string Dir = dumpDir();
    if (Dir.empty() || DumpFailed)
      return PreservedAnalyses::all();

    Module &M = *F.getParent();
    std::string ModName = sanitize(M.getName());
    if (!Round) {
      std::lock_guard<std::mutex> Lock(RoundMu);
      Round = Rounds[ModName]++;
    }

    // Standalone extraction: a CloneModule copy of the module in which F
    // alone keeps its definition; every other function, global and alias
    // lowers to an external declaration. Dropped global initializers are
    // never mapped, so no global blockaddress can reference a removed
    // body; blockaddresses inside F remap to the cloned body's blocks.
    // Ifuncs are cloned verbatim and their resolver bodies kept: LLVM
    // 16+ clones every ifunc unconditionally, and an ifunc whose resolver
    // is a declaration fails the verifier ("IFunc resolver must be a
    // definition"). LLVM 15's CloneModule predates ifunc support and
    // drops them without a trace -- no clone, no VMap entry -- leaving
    // references dangling; recreate those by hand, skipping ones the
    // clone already contains (checking the clone, not VMap: mapping the
    // cloned body's call to the ifunc caches an identity entry in VMap,
    // which would masquerade as "CloneModule handled it"). The live
    // module is never mutated.
    SmallPtrSet<const GlobalValue *, 4> KeepDefinitions;
    KeepDefinitions.insert(&F);
    for (const GlobalIFunc &GI : M.ifuncs()) {
      KeepDefinitions.insert(&GI);
      if (const Function *Resolver = GI.getResolverFunction())
        KeepDefinitions.insert(Resolver);
    }

    ValueToValueMapTy VMap;
    auto ShouldCloneDefinition =
        [&KeepDefinitions](const GlobalValue *GV) {
          return KeepDefinitions.contains(GV);
        };
    std::unique_ptr<Module> Extracted =
        CloneModule(M, VMap, ShouldCloneDefinition);
    if (!Extracted) {
      errs() << "dump_pass: cannot clone module " << ModName << "\n";
      DumpFailed = true;
      return PreservedAnalyses::all();
    }
    for (const GlobalIFunc &GI : M.ifuncs()) {
      if (Extracted->getNamedIFunc(GI.getName()))
        continue;
      auto *NewGI = GlobalIFunc::create(GI.getValueType(),
                                        GI.getAddressSpace(), GI.getLinkage(),
                                        GI.getName(), nullptr, Extracted.get());
      NewGI->copyAttributesFrom(&GI);
      if (const Constant *Resolver = GI.getResolver())
        NewGI->setResolver(cast<Constant>(MapValue(Resolver, VMap)));
    }

    std::string Buf;
    {
      raw_string_ostream OS(Buf);
      Extracted->print(OS, nullptr);
    }

    if (std::error_code EC =
            sys::fs::create_directories(Dir, /*IgnoreExisting=*/true)) {
      dumpError("cannot create", Dir, EC);
      return PreservedAnalyses::all();
    }
    writeDump(Dir, Buf, *Round, ModName);
    return PreservedAnalyses::all();
  }
};

// Extension point selection (compile time): define exactly one
// DUMP_PASS_EP_<NAME> macro (CMake: -DDUMP_PASS_EXTENSION_POINT=<Name>).
// Loop-pass EPs are unsupported: a loop pass sees no whole-function view.
#if defined(DUMP_PASS_EP_PEEPHOLE)
#elif defined(DUMP_PASS_EP_SCALAROPTIMIZERLATE)
#elif defined(DUMP_PASS_EP_VECTORIZERSTART)
#elif defined(DUMP_PASS_EP_CGSCCOPTIMIZERLATE)
#elif defined(DUMP_PASS_EP_PIPELINESTART)
#elif defined(DUMP_PASS_EP_PIPELINEEARLYSIMPLIFICATION)
#elif defined(DUMP_PASS_EP_OPTIMIZEREARLY)
#elif defined(DUMP_PASS_EP_OPTIMIZERLAST)
#elif defined(DUMP_PASS_EP_FULLLINKTIMEOPTIMIZATIONEARLY)
#elif defined(DUMP_PASS_EP_FULLLINKTIMEOPTIMIZATIONLAST)
#else
#error "no DUMP_PASS_EP_<NAME> macro defined: pick one explicitly (e.g. -DDUMP_PASS_EP_PEEPHOLE=1) or build via CMake with -DDUMP_PASS_EXTENSION_POINT=<Name>"
#endif

void passBuilderCallback(PassBuilder &PB) {
#if defined(DUMP_PASS_EP_PEEPHOLE)
  PB.registerPeepholeEPCallback(
      [](FunctionPassManager &FPM, OptimizationLevel) {
        FPM.addPass(DumpFunctionAtEPPass());
      });
#elif defined(DUMP_PASS_EP_SCALAROPTIMIZERLATE)
  PB.registerScalarOptimizerLateEPCallback(
      [](FunctionPassManager &FPM, OptimizationLevel) {
        FPM.addPass(DumpFunctionAtEPPass());
      });
#elif defined(DUMP_PASS_EP_VECTORIZERSTART)
  PB.registerVectorizerStartEPCallback(
      [](FunctionPassManager &FPM, OptimizationLevel) {
        FPM.addPass(DumpFunctionAtEPPass());
      });
#elif defined(DUMP_PASS_EP_CGSCCOPTIMIZERLATE)
  PB.registerCGSCCOptimizerLateEPCallback(
      [](CGSCCPassManager &CPM, OptimizationLevel) {
        CPM.addPass(createCGSCCToFunctionPassAdaptor(DumpFunctionAtEPPass()));
      });
#else
  // Module-level EPs. LLVM 20 passes a ThinOrFullLTOPhase to the
  // PipelineEarlySimplification, OptimizerEarly and OptimizerLast EP
  // callbacks; LLVM 15..19 and PipelineStart /
  // FullLinkTimeOptimization{Early,Last} at every version take only the
  // optimization level.
  [[maybe_unused]] auto AddToModule =
      [](ModulePassManager &MPM, OptimizationLevel) {
        MPM.addPass(createModuleToFunctionPassAdaptor(DumpFunctionAtEPPass()));
      };
#if LLVM_VERSION_MAJOR >= 20
  [[maybe_unused]] auto AddToModuleLTO =
      [](ModulePassManager &MPM, OptimizationLevel, ThinOrFullLTOPhase) {
        MPM.addPass(createModuleToFunctionPassAdaptor(DumpFunctionAtEPPass()));
      };
#endif
#if defined(DUMP_PASS_EP_PIPELINESTART)
  PB.registerPipelineStartEPCallback(AddToModule);
#elif defined(DUMP_PASS_EP_PIPELINEEARLYSIMPLIFICATION)
#if LLVM_VERSION_MAJOR >= 20
  PB.registerPipelineEarlySimplificationEPCallback(AddToModuleLTO);
#else
  PB.registerPipelineEarlySimplificationEPCallback(AddToModule);
#endif
#elif defined(DUMP_PASS_EP_OPTIMIZEREARLY)
#if LLVM_VERSION_MAJOR >= 20
  PB.registerOptimizerEarlyEPCallback(AddToModuleLTO);
#else
  PB.registerOptimizerEarlyEPCallback(AddToModule);
#endif
#elif defined(DUMP_PASS_EP_OPTIMIZERLAST)
#if LLVM_VERSION_MAJOR >= 20
  PB.registerOptimizerLastEPCallback(AddToModuleLTO);
#else
  PB.registerOptimizerLastEPCallback(AddToModule);
#endif
#elif defined(DUMP_PASS_EP_FULLLINKTIMEOPTIMIZATIONEARLY)
  PB.registerFullLinkTimeOptimizationEarlyEPCallback(AddToModule);
#elif defined(DUMP_PASS_EP_FULLLINKTIMEOPTIMIZATIONLAST)
  PB.registerFullLinkTimeOptimizationLastEPCallback(AddToModule);
#endif
#endif
}

} // namespace

PassPluginLibraryInfo getDumpPassPluginInfo() {
  PassPluginLibraryInfo Res;
  Res.APIVersion = LLVM_PLUGIN_API_VERSION;
  Res.PluginName = "dump-pass";
  Res.PluginVersion = LLVM_VERSION_STRING;
  Res.RegisterPassBuilderCallbacks = passBuilderCallback;
  return Res;
}

extern "C" LLVM_ATTRIBUTE_WEAK PassPluginLibraryInfo llvmGetPassPluginInfo() {
  return getDumpPassPluginInfo();
}
