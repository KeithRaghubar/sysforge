# The stand-in llvm tree. See PKGBUILD.
cmake_minimum_required(VERSION 3.20)
project(e2e-llvm CXX)
add_library(e2e-llvm SHARED lib.cpp)
install(TARGETS e2e-llvm LIBRARY DESTINATION lib/sysforge-e2e)
