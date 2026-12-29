# Host build of the IDF-free firmware components (screen model, renderer,
# fonts, frame) with doctest. Configure with the portable toolchain:
#
#   cmake -S host -B C:/esp/build/pocket-host -G Ninja ^
#     -DCMAKE_C_COMPILER=C:/esp/mingw64/bin/gcc.exe ^
#     -DCMAKE_CXX_COMPILER=C:/esp/mingw64/bin/g++.exe ^
#     -DCMAKE_MAKE_PROGRAM=C:/esp/tools/tools/ninja/1.12.1/ninja.exe
#   cmake --build C:/esp/build/pocket-host && C:/esp/build/pocket-host/tests
cmake_minimum_required(VERSION 3.16)
project(pocket_host C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS ON)
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE RelWithDebInfo)
endif()

set(FW ${CMAKE_CURRENT_SOURCE_DIR}/..)

add_library(pocket_ui STATIC
    ${FW}/components/display/frame.cpp
    ${FW}/components/screen_model/types.cpp
    ${FW}/components/screen_model/commands.cpp
    ${FW}/components/screen_model/navigator.cpp
    ${FW}/components/ui_mono/canvas.cpp
    ${FW}/components/ui_mono/mono_renderer.cpp
    ${FW}/components/ui_mono/fonts/spleen_5x8.cpp
    ${FW}/components/ui_mono/fonts/spleen_6x12.cpp
    ${FW}/components/ui_mono/fonts/spleen_8x16.cpp
    ${FW}/components/audio/adpcm.cpp
    ${FW}/components/protocol/decode.cpp
    ${FW}/components/protocol/encode.cpp
    ${FW}/components/protocol/audio_frame.cpp
    ${FW}/components/protocol/ble_framing.cpp
    ${FW}/components/session/core.cpp
    ${FW}/components/session/local_screens.cpp
)
target_include_directories(pocket_ui PUBLIC
    ${FW}/components/core/include
    ${FW}/components/display/include
    ${FW}/components/screen_model/include
    ${FW}/components/ui_mono/include
    ${FW}/components/audio/include
    ${FW}/components/protocol/include
    ${FW}/components/session/include
)
# Same flags as the device build so the host catches the same mistakes.
target_compile_options(pocket_ui PRIVATE -Wall -Wextra -Werror -fno-exceptions -fno-rtti)

# cJSON straight from the ESP-IDF tree (the device build uses the same copy
# through the `json` component).
if(NOT CJSON_DIR)
    if(DEFINED ENV{IDF_PATH})
        set(CJSON_DIR "$ENV{IDF_PATH}/components/json/cJSON")
    else()
        set(CJSON_DIR "C:/esp/esp-idf/components/json/cJSON")
    endif()
endif()
add_library(cjson STATIC ${CJSON_DIR}/cJSON.c)
target_include_directories(cjson PUBLIC ${CJSON_DIR})
target_compile_definitions(cjson PRIVATE CJSON_NESTING_LIMIT=16)  # same limit as the device build
target_link_libraries(pocket_ui PUBLIC cjson)

add_executable(tests
    tests/test_main.cpp
    tests/test_canvas.cpp
    tests/test_glide.cpp
    tests/test_navigator.cpp
    tests/test_renderer.cpp
    tests/test_adpcm.cpp
    tests/test_protocol.cpp
    tests/test_ble_framing.cpp
    tests/test_session.cpp
)
target_include_directories(tests PRIVATE third_party tests)
target_link_libraries(tests PRIVATE pocket_ui)
# Static runtime so the binary runs without the MinGW DLLs on PATH.
if(MINGW)
  target_link_options(tests PRIVATE -static)
endif()
target_compile_options(tests PRIVATE -Wall -Wextra)
# The BLE framing vectors are the brain's committed file: one source of truth.
target_compile_definitions(tests PRIVATE GOLDEN_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/golden"
    VECTOR_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/vectors"
    BLE_VECTORS="${FW}/../brain/pocket_brain/protocol/vectors/ble_framing.json")
