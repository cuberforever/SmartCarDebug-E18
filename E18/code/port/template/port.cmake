target_sources(smartcar_agent PRIVATE "${CMAKE_CURRENT_LIST_DIR}/agent_port.c")
# Add the board implementation here in your copy of this directory.
target_compile_definitions(smartcar_agent PUBLIC SMARTCAR_ENABLE_FLASH=0)
