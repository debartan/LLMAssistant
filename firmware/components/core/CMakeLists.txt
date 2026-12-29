idf_component_register(
    SRCS "core.cpp"
    INCLUDE_DIRS "include"
    REQUIRES esp_common log heap freertos
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
