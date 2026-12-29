idf_component_register(
    SRCS "core.cpp" "local_screens.cpp" "session.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core protocol screen_model audio board display input settings link esp_timer esp_ringbuf freertos log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
