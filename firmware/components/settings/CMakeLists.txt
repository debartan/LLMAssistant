idf_component_register(
    SRCS "settings.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core nvs_flash freertos log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
