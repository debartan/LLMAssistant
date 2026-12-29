idf_component_register(
    SRCS "canvas.cpp" "mono_renderer.cpp"
         "fonts/spleen_5x8.cpp" "fonts/spleen_6x12.cpp" "fonts/spleen_8x16.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core screen_model display
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
