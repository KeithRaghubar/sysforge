# The stand-in llvm tree (4.0.1-DEV2): what sysforge's BOLT step reads of a real
# one, in seconds. See PKGBUILD.
cmake_minimum_required(VERSION 3.20)
project(e2e-llvm CXX)
set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)
set(CMAKE_LIBRARY_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/lib)
set(CMAKE_SKIP_INSTALL_RPATH ON)

add_library(clang-cpp SHARED clang/lib/parse.cpp clang/lib/sema.cpp clang/lib/codegen.cpp)
set_target_properties(clang-cpp PROPERTIES VERSION 0.1 SOVERSION 0.1)
add_executable(clang++ driver.cpp)
target_link_libraries(clang++ PRIVATE clang-cpp)

# A real tree builds its own BOLT; this one takes the repo's. The runtime needs
# relaxing first: GCC built it with -fno-plt (relax_runtime.py).
file(MAKE_DIRECTORY ${CMAKE_BINARY_DIR}/bin ${CMAKE_BINARY_DIR}/lib)
file(CREATE_LINK /usr/bin/llvm-bolt ${CMAKE_BINARY_DIR}/bin/llvm-bolt SYMBOLIC)
file(CREATE_LINK /usr/bin/merge-fdata ${CMAKE_BINARY_DIR}/bin/merge-fdata SYMBOLIC)
add_custom_command(OUTPUT ${CMAKE_BINARY_DIR}/lib/libbolt_rt_instr.a
    COMMAND python3 ${CMAKE_SOURCE_DIR}/relax_runtime.py /usr/lib/libbolt_rt_instr.a
            ${CMAKE_BINARY_DIR}/lib/libbolt_rt_instr.a
    DEPENDS relax_runtime.py)
add_custom_target(bolt_rt ALL DEPENDS ${CMAKE_BINARY_DIR}/lib/libbolt_rt_instr.a)

# Every real llvm tree has steps ninja always runs (builtins, runtimes), so
# `ninja -n` never says "no work to do" on a finished one (4.0.1-B9).
include(ExternalProject)
ExternalProject_Add(builtins SOURCE_DIR ${CMAKE_SOURCE_DIR}/clang
    CONFIGURE_COMMAND "" BUILD_COMMAND ${CMAKE_COMMAND} -E true INSTALL_COMMAND ""
    BUILD_ALWAYS ON)

install(TARGETS clang-cpp LIBRARY DESTINATION lib/sysforge-e2e)
