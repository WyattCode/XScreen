using System.Collections;
using System.Reflection;
using System.Text.RegularExpressions;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using XScreen.Core;

namespace XScreen.Review;

public sealed partial class ReviewApplication
{
    // The channel header bands are the app's only fixed-pixel rows. A Chinese title at
    // 26px needs a line box about 35px tall, so a band cut to the font size crops the
    // glyph bounds; measure what each band arranges against what it has to hold.
    async Task RunChannelMetrics()
    {
        try
        {
            await Until(() => fake.InitialReadEntered.IsSet); fake.InitialReadRelease.Set(); await Idle();
            var root = (Grid)Get(window!, "root"); var pages = (SelectorBar)Get(window!, "pages");
            var rows = (IDictionary)Get(window!, "rows");
            pages.SelectedItem = pages.Items[0];
            foreach (var (width, height, mode) in new[] { (1220, 1080, "normal"), (1000, 800, "compact") })
            {
                Call(window!, "ResizeLogical", width, height);
                await Task.Delay(400); root.UpdateLayout();
                foreach (var channel in rows.Values)
                {
                    var view = (Grid)Get(channel, "View");
                    string control = (string)Get(Get(channel, "Spec")!, "Name");
                    foreach (var element in view.Children.OfType<FrameworkElement>())
                    {
                        int band = Grid.GetRow(element);
                        if (band > 2) continue;
                        double needed = element switch
                        {
                            TextBlock text => Math.Ceiling(text.FontSize * 1.35),
                            FontIcon icon => icon.FontSize,
                            Image picture => picture.Height,
                            _ => 0
                        };
                        if (needed == 0) continue;
                        Check(view.RowDefinitions[band].Height.Value + 0.5 >= needed,
                            $"{control} header band {band} arranges its full content height in {mode}",
                            new { kind = element.GetType().Name, needed = Math.Round(needed, 1), measured = Math.Round(Math.Max(element.ActualHeight, element.DesiredSize.Height), 2), bandHeight = view.RowDefinitions[band].Height.Value });
                    }
                    Check(view.RowDefinitions[0].Height.Value >= 30 && view.RowDefinitions[1].Height.Value >= 34,
                        $"{control} header keeps a full icon and title line box in {mode}",
                        new { iconBand = view.RowDefinitions[0].Height.Value, titleBand = view.RowDefinitions[1].Height.Value });
                }
                await (Task)Call(window!, "Capture", ReviewProgram.ReportPath + "." + mode + ".png")!;
            }
            var palette = typeof(XScreen.App.ScreenApplication).Assembly.GetTypes().Single(t => t.Name == "Palette");
            var accent = ((SolidColorBrush)palette.GetField("Accent", BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static)!.GetValue(null)!).Color;
            string expected = $"#{accent.R:X2}{accent.G:X2}{accent.B:X2}";
            string glyph = File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "Assets", "Sharpness.svg"));
            Check(Regex.IsMatch(glyph, "fill=\"" + expected + "\"", RegexOptions.IgnoreCase),
                "The sharpness asset carries the accent colour the other two glyphs get from the palette",
                new { accent = expected });
            Check(fake.Writes.Count == 0 && WindowsMonitorTransport.NativeReadAttempts == 0 && WindowsMonitorTransport.NativeWriteAttempts == 0,
                "Header metrics and layout switching perform no monitor I/O");
        }
        catch (Exception ex) { failures++; Environment.ExitCode = 1; results.Add(new { harnessError = ex.ToString() }); }
        finally { fake.InitialReadRelease.Set(); WriteReport(); await (Task)Call(window!, "ExitAsync")!; }
    }
}
