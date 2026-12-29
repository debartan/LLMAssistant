idf_component_register(
    SRCS "board.cpp"
    INCLUDE_DIRS "include"
    REQUIRES core esp_driver_i2c esp_driver_gpio esp_driver_spi esp_lcd esp_lcd_co5300 esp_lcd_touch esp_lcd_touch_ft5x06 esp_timer log
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
