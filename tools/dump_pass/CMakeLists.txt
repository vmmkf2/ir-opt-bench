# dump_pass: LLVM pass plugin that dumps each function's IR at one PassBuilder
# extension point (see dump_pass.cpp and AGENTS.md).
#
# Standalone build, against any LLVM >= 15:
#       cmake -S tools/dump_pass -B /tmp/dump-build \
#             -DLLVM_ROOT=/path/to/llvm-install \
#             -DDUMP_PASS_EXTENSION_POINT=OptimizerLast \
#             -DDUMP_PASS_DIR=/tmp/ep-dumps
#       cmake --build /tmp/dump-build
#
# Options:
#   LLVM_ROOT / LLVM_DIR          LLVM install prefix / its lib/cmake/llvm
#                                 (default: the llvm-config found on PATH)
#   DUMP_PASS_DIR                 REQUIRED: default dump directory baked
#                                 into the plugin; the DUMP_PASS_DIR
#                                 environment variable overrides it at run
#                                 time
#   DUMP_PASS_EXTENSION_POINT     REQUIRED: where to dump; see the STRINGS
#                                 list below

# The EP is baked in at compile time, and one build dir holds exactly one
# configuration — every build names its EP in the output
# (libdumpPass-<EP>.so) so plugins for different extension points stay
# distinguishable and never overwrite each other.

cmake_minimum_required(VERSION 3.16)

# LLVM 15's cmake config runs check_c_source_compiles (FindFFI/
# FindTerminfo), so C must be enabled alongside CXX.
project(dump_pass C CXX)

set(DUMP_PASS_DIR "" CACHE PATH
    "Default dump directory baked into the plugin (required, no default)")

set(DUMP_PASS_EXTENSION_POINTS
    Peephole ScalarOptimizerLate VectorizerStart CGSCCOptimizerLate
    PipelineStart PipelineEarlySimplification OptimizerEarly OptimizerLast
    FullLinkTimeOptimizationEarly FullLinkTimeOptimizationLast)
set(DUMP_PASS_EXTENSION_POINT "" CACHE STRING
    "PassBuilder extension point to dump at (required, no default)")
set_property(CACHE DUMP_PASS_EXTENSION_POINT PROPERTY STRINGS
             ${DUMP_PASS_EXTENSION_POINTS})

# Both dump options must be pointed at explicitly — no silent defaults.
if(NOT DUMP_PASS_EXTENSION_POINT)
  string(REPLACE ";" ", " _ep_list "${DUMP_PASS_EXTENSION_POINTS}")
  message(FATAL_ERROR
          "DUMP_PASS_EXTENSION_POINT is required: pass "
          "-DDUMP_PASS_EXTENSION_POINT=<name>. "
          "Choose one of: ${_ep_list}")
endif()
if(NOT DUMP_PASS_DIR)
  message(FATAL_ERROR
          "DUMP_PASS_DIR is required: pass -DDUMP_PASS_DIR=<path> "
          "(baked into the plugin as DUMP_PASS_DEFAULT_DIR; the "
          "DUMP_PASS_DIR environment variable overrides it at run time)")
endif()

# Case-insensitive match against the supported list; normalize to canonical
# spelling.
set(_dump_pass_ep "")
foreach(_ep IN LISTS DUMP_PASS_EXTENSION_POINTS)
  if(_ep STREQUAL DUMP_PASS_EXTENSION_POINT)
    set(_dump_pass_ep "${_ep}")
  else()
    string(TOLOWER "${_ep}" _a)
    string(TOLOWER "${DUMP_PASS_EXTENSION_POINT}" _b)
    if(_a STREQUAL _b)
      set(_dump_pass_ep "${_ep}")
    endif()
  endif()
endforeach()
if(NOT _dump_pass_ep)
  string(REPLACE ";" ", " _list "${DUMP_PASS_EXTENSION_POINTS}")
  message(FATAL_ERROR
          "DUMP_PASS_EXTENSION_POINT='${DUMP_PASS_EXTENSION_POINT}' is not "
          "supported. Choose one of: ${_list}")
endif()
string(TOUPPER "${_dump_pass_ep}" _dump_pass_ep_upper)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE RelWithDebInfo)
endif()
if(LLVM_ROOT AND NOT LLVM_DIR)
  set(LLVM_DIR "${LLVM_ROOT}/lib/cmake/llvm")
endif()
if(NOT LLVM_DIR)
  # Default: the LLVM exposed on PATH, located through llvm-config.
  find_program(DUMP_PASS_LLVM_CONFIG llvm-config)
  if(DUMP_PASS_LLVM_CONFIG)
    execute_process(
        COMMAND ${DUMP_PASS_LLVM_CONFIG} --cmakedir
        OUTPUT_VARIABLE _llvm_cmake_dir
        OUTPUT_STRIP_TRAILING_WHITESPACE)
    if(_llvm_cmake_dir AND EXISTS "${_llvm_cmake_dir}")
      set(LLVM_DIR "${_llvm_cmake_dir}")
    endif()
  endif()
endif()
find_package(LLVM REQUIRED CONFIG)
if(LLVM_VERSION_MAJOR LESS 15)
  message(FATAL_ERROR "dump_pass needs LLVM >= 15, found ${LLVM_PACKAGE_VERSION}")
endif()
message(STATUS "dump_pass: LLVM ${LLVM_PACKAGE_VERSION} via ${LLVM_DIR}")

add_library(dumpPassLLVM INTERFACE)
target_include_directories(dumpPassLLVM SYSTEM INTERFACE ${LLVM_INCLUDE_DIRS})
if(APPLE)
  target_link_options(dumpPassLLVM INTERFACE -Wl,-undefined,dynamic_lookup)
else()
  target_link_libraries(dumpPassLLVM INTERFACE LLVM)
endif()
# LLVM_DEFINITIONS may arrive as a space-separated string (Ubuntu's cmake
# exports) or a list — normalize to a list, and drop the redundant
# -D_GNU_SOURCE (clang already predefines it in gnu++ modes; redefining
# it to empty triggers -Wmacro-redefined).
separate_arguments(_dump_pass_flags NATIVE_COMMAND "${LLVM_DEFINITIONS}")
list(FILTER _dump_pass_flags EXCLUDE REGEX "^-D_GNU_SOURCE$")
if(NOT LLVM_ENABLE_RTTI)
  list(APPEND _dump_pass_flags -fno-rtti)
endif()
if(NOT LLVM_ENABLE_EH)
  list(APPEND _dump_pass_flags -fno-exceptions)
endif()
set(_dump_pass_libdir "${LLVM_LIBRARY_DIR}")

# Probe: can the chosen compiler actually compile these LLVM headers
# against the host's libstdc++? An old clang cannot parse much newer
# GCC libstdc++ headers (clang 15 + GCC 16: "stl_iterator.h: member
# access into incomplete type __normal_iterator"). Fail configure with
# one actionable message instead of a wall of template errors mid-build.
# Cached: only the first configure pays the compile.
include(CheckCXXSourceCompiles)
set(CMAKE_REQUIRED_INCLUDES ${LLVM_INCLUDE_DIRS})
string(REPLACE ";" " " _dp_probe_flags "${_dump_pass_flags}")
set(CMAKE_REQUIRED_FLAGS "${_dp_probe_flags}")
# Compile-only: the headers' inline functions reference LLVM symbols, so
# an executable link would fail without the LLVM libs.
set(_dp_try_target ${CMAKE_TRY_COMPILE_TARGET_TYPE})
set(CMAKE_TRY_COMPILE_TARGET_TYPE STATIC_LIBRARY)
check_cxx_source_compiles([==[
#include "llvm/Analysis/CGSCCPassManager.h"
#include "llvm/IR/Function.h"
#include "llvm/IR/Module.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/SHA256.h"
#include "llvm/Transforms/Utils/Cloning.h"
int main() { return 0; }
]==] dump_pass_headers_compile)
set(CMAKE_TRY_COMPILE_TARGET_TYPE ${_dp_try_target})
unset(CMAKE_REQUIRED_FLAGS)
unset(CMAKE_REQUIRED_INCLUDES)
if(NOT dump_pass_headers_compile)
  message(FATAL_ERROR
          "The selected C++ compiler (${CMAKE_CXX_COMPILER}) cannot "
          "compile these LLVM ${LLVM_PACKAGE_VERSION} headers against "
          "this host's libstdc++ (old clang + newer GCC headers: "
          "stl_iterator.h __normal_iterator errors). Build this variant "
          "with the system g++ instead (ABI-compatible with the distro "
          "LLVM): wipe the build dir and re-run cmake with "
          "-DCMAKE_CXX_COMPILER=g++")
endif()

add_library(dumpPass SHARED dump_pass.cpp)
target_link_libraries(dumpPass PRIVATE dumpPassLLVM)
target_compile_options(dumpPass PRIVATE ${_dump_pass_flags})
target_compile_features(dumpPass PRIVATE cxx_std_17)
set_target_properties(dumpPass PROPERTIES POSITION_INDEPENDENT_CODE ON)

target_compile_definitions(dumpPass PRIVATE
  DUMP_PASS_EP_${_dump_pass_ep_upper}=1)
# Quoted so the macro expands to a C string literal; any path characters
# that matter to C (backslash, quote) are escaped.
string(REPLACE "\\" "\\\\" _dir "${DUMP_PASS_DIR}")
string(REPLACE "\"" "\\\"" _dir "${_dir}")
target_compile_definitions(dumpPass PRIVATE
  "DUMP_PASS_DEFAULT_DIR=\"${_dir}\"")

set_target_properties(dumpPass PROPERTIES OUTPUT_NAME "dumpPass-${_dump_pass_ep}")
if(_dump_pass_libdir AND NOT APPLE)
  set_target_properties(dumpPass PROPERTIES BUILD_RPATH "${_dump_pass_libdir}")
endif()

message(STATUS "dump_pass: extension point=${_dump_pass_ep}, default dir='${DUMP_PASS_DIR}'")
