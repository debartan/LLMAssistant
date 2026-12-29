idf_component_register(
    SRCS "types.cpp" "commands.cpp" "navigator.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
