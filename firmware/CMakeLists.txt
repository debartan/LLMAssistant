cmake_minimum_required(VERSION 3.16)

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(pocket)

# cJSON recurses once per nesting level and its default limit of 1000 would
# need far more than the session task's 8 KiB stack. Protocol v1 nests at most
# 3 deep; protocol::decode() refuses deeper messages before parsing
# (protocol::kMaxJsonDepth, same number), this is the belt and braces for any
# other cJSON_Parse call. The check lives in cJSON.c, so the define must reach
# the json component, not ours. The host build sets the same limit.
idf_component_get_property(pocket_json_lib json COMPONENT_LIB)
target_compile_definitions(${pocket_json_lib} PRIVATE CJSON_NESTING_LIMIT=16)
