cmake_minimum_required(VERSION 3.16)
project(SmartCarAgent LANGUAGES C)

# A firmware project sets SMARTCAR_PORT before add_subdirectory().
if(NOT SMARTCAR_PORT MATCHES "^[a-zA-Z0-9_]+$")
    message(FATAL_ERROR "Set SMARTCAR_PORT to one directory name under port/")
endif()
set(port_dir "${CMAKE_CURRENT_SOURCE_DIR}/port/${SMARTCAR_PORT}")
if(NOT EXISTS "${port_dir}/port.cmake")
    message(FATAL_ERROR "Missing ${port_dir}/port.cmake")
endif()

add_library(smartcar_agent STATIC core/agent.c core/agent_log.c core/agent_image.c
    core/flash/parameter_store.c core/flash/flash_store.c)
target_compile_features(smartcar_agent PUBLIC c_std_11)
target_include_directories(smartcar_agent PUBLIC core core/flash)
target_include_directories(smartcar_agent PRIVATE "${port_dir}")
include("${port_dir}/port.cmake")

if(CMAKE_SOURCE_DIR STREQUAL CMAKE_CURRENT_SOURCE_DIR AND SMARTCAR_PORT STREQUAL "template")
    enable_testing()
    add_executable(port_smoke tests/port_smoke.c)
    target_include_directories(port_smoke PRIVATE "${port_dir}")
    target_link_libraries(port_smoke PRIVATE smartcar_agent)
    add_test(NAME agent_handshake COMMAND port_smoke)
endif()
