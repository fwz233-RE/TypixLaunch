/* Board-specific electrical RGB output gating for the 0720 ESP32-S3.
 * IDF 5.4 has no public stop-stream API. Keep DMA/framebuffers alive, but
 * disable ALL RGB pad outputs before MUX handoff. This is not a DMA power
 * saving claim. gpio_set_direction(INPUT) also selects software OE control
 * in IDF's gpio_output_disable(), so peripheral OE cannot keep driving.
 * Restoring only direction is insufficient: OUTPUT resets matrix routing.
 * Restore the same signal map used by esp_lcd's RGB driver afterwards.
 * GPIO47/48 (LCD boot SPI / live I2S) and backlight LEDC are never touched.
 */
#include "board_pins.h"
#include "esp_lcd_panel_rgb.h"
#include "driver/gpio.h"
#include "esp_rom_gpio.h"
#include "soc/gpio_sig_map.h"

static const struct { int pin,signal; } rgb_pads[] = {
    {PIN_LCD_PCLK,LCD_PCLK_IDX}, {PIN_LCD_DE,LCD_H_ENABLE_IDX},
    {PIN_LCD_HSYNC,LCD_H_SYNC_IDX}, {PIN_LCD_VSYNC,LCD_V_SYNC_IDX},
    {PIN_LCD_B3,LCD_DATA_OUT0_IDX}, {PIN_LCD_B4,LCD_DATA_OUT1_IDX},
    {PIN_LCD_B5,LCD_DATA_OUT2_IDX}, {PIN_LCD_B6,LCD_DATA_OUT3_IDX},
    {PIN_LCD_B7,LCD_DATA_OUT4_IDX}, {PIN_LCD_G2,LCD_DATA_OUT5_IDX},
    {PIN_LCD_G3,LCD_DATA_OUT6_IDX}, {PIN_LCD_G4,LCD_DATA_OUT7_IDX},
    {PIN_LCD_G5,LCD_DATA_OUT8_IDX}, {PIN_LCD_G6,LCD_DATA_OUT9_IDX},
    {PIN_LCD_G7,LCD_DATA_OUT10_IDX}, {PIN_LCD_R3,LCD_DATA_OUT11_IDX},
    {PIN_LCD_R4,LCD_DATA_OUT12_IDX}, {PIN_LCD_R5,LCD_DATA_OUT13_IDX},
    {PIN_LCD_R6,LCD_DATA_OUT14_IDX}, {PIN_LCD_R7,LCD_DATA_OUT15_IDX}
};

esp_err_t mix_board_rgb_scanout_suspend(esp_lcd_panel_handle_t panel)
{
    if(!panel)return ESP_ERR_INVALID_ARG;
    esp_err_t result=ESP_OK;
    for(unsigned i=0;i<sizeof(rgb_pads)/sizeof(rgb_pads[0]);i++){
        esp_err_t e=gpio_set_direction(rgb_pads[i].pin,GPIO_MODE_INPUT);
        if(e!=ESP_OK)result=e; /* attempt every pad even after one failure */
    }
    return result;
}

esp_err_t mix_board_rgb_scanout_resume(esp_lcd_panel_handle_t panel)
{
    if(!panel)return ESP_ERR_INVALID_ARG;
    /* Connect pixel clock last. MUX still isolates Linux; the main task
     * presents a new ESP frame before restoring its backlight. */
    for(unsigned i=sizeof(rgb_pads)/sizeof(rgb_pads[0]);i>0;i--){
        unsigned j=i-1;
        esp_err_t e=gpio_set_direction(rgb_pads[j].pin,GPIO_MODE_OUTPUT);
        if(e!=ESP_OK){mix_board_rgb_scanout_suspend(panel);return e;}
        esp_rom_gpio_connect_out_signal(rgb_pads[j].pin,rgb_pads[j].signal,false,false);
    }
    esp_err_t e=esp_lcd_rgb_panel_restart(panel);
    if(e!=ESP_OK)mix_board_rgb_scanout_suspend(panel);
    return e;
}
