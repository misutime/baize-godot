using System;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Xml.Linq;
using Microsoft.Build.Construction;
using Microsoft.Build.Evaluation;
using GodotTools.Shared;
using NuGet.Configuration;

namespace GodotTools.ProjectEditor
{
    public static class ProjectGenerator
    {
        public static string GodotSdkAttrValue => $"Godot.NET.Sdk/{GeneratedGodotNupkgsVersions.GodotNETSdk}";

        private static bool UsesWorkspaceCache(string version) =>
            version.Contains("-misu.zh-hans.", StringComparison.Ordinal) ||
            version.Contains("-misu.en.", StringComparison.Ordinal);

        public static string GodotMinimumRequiredTfm => "net10.0";

        public static ProjectRootElement GenGameProject(string name)
        {
            if (name.Length == 0)
                throw new ArgumentException("Project name is empty.", nameof(name));

            var root = ProjectRootElement.Create(NewProjectFileOptions.None);

            root.Sdk = GodotSdkAttrValue;

            var mainGroup = root.AddPropertyGroup();
            mainGroup.AddProperty("TargetFramework", GodotMinimumRequiredTfm);

            // Non-gradle builds require .NET 10 to match the jar libraries included in the export template.
            var net10 = mainGroup.AddProperty("TargetFramework", "net10.0");
            net10.Condition = " '$(GodotTargetPlatform)' == 'android' ";

            mainGroup.AddProperty("EnableDynamicLoading", "true");

            string sanitizedName = IdentifierUtils.SanitizeQualifiedIdentifier(name, allowEmptyIdentifiers: true);

            // If the name is not a valid namespace, manually set RootNamespace to a sanitized one.
            if (sanitizedName != name)
                mainGroup.AddProperty("RootNamespace", sanitizedName);

            return root;
        }

        public static string GenAndSaveGameProject(string dir, string name, string editorToolsDir)
        {
            if (name.Length == 0)
                throw new ArgumentException("Project name is empty.", nameof(name));

            string path = Path.Combine(dir, name + ".csproj");

            var root = GenGameProject(name);
            ConfigureLocalNuGetSourceIfNeeded(dir, editorToolsDir);

            // Save (without BOM)
            root.Save(path, new UTF8Encoding(encoderShouldEmitUTF8Identifier: false));

            return Guid.NewGuid().ToString().ToUpperInvariant();
        }

        public static void ConfigureLocalNuGetSourceIfNeeded(string projectDir, string editorToolsDir)
        {
            string version = GeneratedGodotNupkgsVersions.GodotNETSdk;
            if (!version.Contains("-misu.", StringComparison.Ordinal))
                return;

            const string sourceKey = "Baize Godot Local";
            string localFeed = Path.Combine(editorToolsDir, "nupkgs");
            string[] packageIds = ["Godot.NET.Sdk", "GodotSharp", "GodotSharpEditor", "Godot.SourceGenerators"];
            foreach (string packageId in packageIds)
            {
                string package = Path.Combine(localFeed, $"{packageId}.{version}.nupkg");
                if (!File.Exists(package))
                    throw new FileNotFoundException($"The local Godot NuGet package is missing: {package}", package);
            }

            string configPath = Directory.EnumerateFiles(projectDir)
                .FirstOrDefault(path => Path.GetFileName(path).Equals("NuGet.Config", StringComparison.OrdinalIgnoreCase))
                ?? Path.Combine(projectDir, "NuGet.Config");
            var config = File.Exists(configPath) ? XDocument.Load(configPath) : new XDocument(new XElement("configuration"));
            var configuration = config.Root;
            if (configuration?.Name != "configuration")
                throw new InvalidDataException($"Invalid NuGet configuration: {configPath}");
            var original = new XDocument(config);

            var settings = Settings.LoadDefaultSettings(projectDir);
            var mappings = configuration.Element("packageSourceMapping");
            if (mappings == null)
            {
                mappings = new XElement("packageSourceMapping");
                configuration.Add(mappings);
            }

            if (!PackageSourceMapping.GetPackageSourceMapping(settings).IsEnabled)
            {
                // Enabling package source mapping must preserve access to inherited sources for other dependencies.
                foreach (var source in new PackageSourceProvider(settings).LoadPackageSources())
                {
                    if (source.IsEnabled && !source.Name.Equals(sourceKey, StringComparison.OrdinalIgnoreCase))
                        mappings.Add(new XElement("packageSource", new XAttribute("key", source.Name),
                            new XElement("package", new XAttribute("pattern", "*"))));
                }
            }

            var localMapping = mappings.Elements("packageSource")
                .FirstOrDefault(element => string.Equals((string?)element.Attribute("key"), sourceKey, StringComparison.OrdinalIgnoreCase));
            if (localMapping == null)
            {
                localMapping = new XElement("packageSource", new XAttribute("key", sourceKey));
                mappings.Add(localMapping);
            }

            foreach (string packageId in packageIds)
            {
                if (!localMapping.Elements("package").Any(element =>
                    string.Equals((string?)element.Attribute("pattern"), packageId, StringComparison.OrdinalIgnoreCase)))
                {
                    localMapping.Add(new XElement("package", new XAttribute("pattern", packageId)));
                }
            }

            var sources = configuration.Element("packageSources");
            if (sources == null)
            {
                sources = new XElement("packageSources");
                mappings.AddBeforeSelf(sources);
            }

            var localSource = sources.Elements("add")
                .FirstOrDefault(element => string.Equals((string?)element.Attribute("key"), sourceKey, StringComparison.OrdinalIgnoreCase));
            if (localSource == null)
            {
                localSource = new XElement("add", new XAttribute("key", sourceKey));
                sources.Add(localSource);
            }
            localSource.SetAttributeValue("value", Path.GetRelativePath(projectDir, localFeed));
            if (UsesWorkspaceCache(version))
            {
                string cache = Path.GetFullPath(Path.Combine(editorToolsDir, "..", "..", "misu", "nuget-cache"));
                var options = configuration.Element("config");
                if (options == null)
                {
                    options = new XElement("config");
                    configuration.AddFirst(options);
                }
                var cacheOption = options.Elements("add").FirstOrDefault(element =>
                    string.Equals((string?)element.Attribute("key"), "globalPackagesFolder", StringComparison.OrdinalIgnoreCase));
                if (cacheOption == null)
                {
                    options.Add(new XElement("add", new XAttribute("key", "globalPackagesFolder"),
                        new XAttribute("value", Path.GetRelativePath(projectDir, cache))));
                }
            }

            if (XNode.DeepEquals(original, config))
                return;

            string temporaryPath = Path.Combine(projectDir, $"{Guid.NewGuid():N}.nuget.tmp");
            try
            {
                config.Save(temporaryPath);
                File.Move(temporaryPath, configPath, overwrite: true);
            }
            finally
            {
                File.Delete(temporaryPath);
            }
        }
    }
}
