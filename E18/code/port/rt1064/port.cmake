# External projects provide the RT1064 SDK, FreeRTOS, board headers and
# smartcar_build_id.h. The E18 reference build uses CMSIS, not this fragment.
target_sources(smartcar_agent PRIVATE
    "${CMAKE_CURRENT_LIST_DIR}/agent_port.c"
    "${CMAKE_CURRENT_LIST_DIR}/app_usb.c"
    "${CMAKE_CURRENT_LIST_DIR}/flash_store_rt1064.c")
target_compile_definitions(smartcar_agent PUBLIC AGENT_ENABLE_STATS=1
    AGENT_ENABLE_LOG=1 AGENT_LOG_FROM_ISR=1 AGENT_ENABLE_PARAM_FLASH=1)
