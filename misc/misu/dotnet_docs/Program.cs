using System.Text.Json;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;

if (args.Length != 1)
    throw new ArgumentException("Pass the GodotSharp API assembly directory.");

var frameworkPaths = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")!).Split(Path.PathSeparator);
var apiReferences = new[] { "GodotSharp", "GodotSharpEditor" }.ToDictionary(
    name => name, name => MetadataReference.CreateFromFile(Path.Combine(args[0], name + ".dll")));
var compilation = CSharpCompilation.Create("Inventory")
    .AddReferences(frameworkPaths.Select(path => MetadataReference.CreateFromFile(path)))
    .AddReferences(apiReferences.Values);
var inventory = new Dictionary<string, Dictionary<string, MemberInfo>>();
foreach (var (name, reference) in apiReferences)
{
    var assembly = (IAssemblySymbol)compilation.GetAssemblyOrModuleSymbol(reference)!;
    var members = new Dictionary<string, MemberInfo>();
    foreach (var symbol in TypesInNamespace(assembly.GlobalNamespace).SelectMany(Surface))
    {
        string? id = symbol.GetDocumentationCommentId();
        if (id == null)
            continue;
        var deprecated = Attribute(symbol, "System.ObsoleteAttribute");
        var parameters = symbol switch
        {
            IMethodSymbol method => method.Parameters.Select(parameter => parameter.Name).ToArray(),
            IPropertySymbol property => property.Parameters.Select(parameter => parameter.Name).ToArray(),
            _ => Array.Empty<string>(),
        };
        var typeParameters = symbol switch
        {
            IMethodSymbol method => method.TypeParameters.Select(parameter => parameter.Name).ToArray(),
            INamedTypeSymbol type => type.TypeParameters.Select(parameter => parameter.Name).ToArray(),
            _ => Array.Empty<string>(),
        };
        var overridden = symbol switch
        {
            IMethodSymbol method => (ISymbol?)method.OverriddenMethod,
            IPropertySymbol property => property.OverriddenProperty,
            IEventSymbol signal => signal.OverriddenEvent,
            _ => null,
        };
        members.TryAdd(id, new MemberInfo(
            IsHidden(symbol), parameters, typeParameters,
            symbol is IMethodSymbol { MethodKind: not MethodKind.Constructor and not MethodKind.Destructor, ReturnsVoid: false },
            overridden?.GetDocumentationCommentId(),
            deprecated?.ConstructorArguments.FirstOrDefault().Value as string));
    }
    inventory.Add(name, members);
}
Console.Write(JsonSerializer.Serialize(inventory, new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.CamelCase }));

static IEnumerable<INamedTypeSymbol> TypesInNamespace(INamespaceSymbol space)
{
    foreach (var type in space.GetTypeMembers())
        yield return type;
    foreach (var type in space.GetNamespaceMembers().SelectMany(TypesInNamespace))
        yield return type;
}

static bool IsVisible(ISymbol symbol) =>
    symbol.DeclaredAccessibility is Accessibility.Public or Accessibility.Protected or Accessibility.ProtectedOrInternal;

static IEnumerable<ISymbol> Surface(INamedTypeSymbol type)
{
    if (!IsVisible(type))
        yield break;
    yield return type;
    foreach (var member in type.GetMembers())
    {
        if (member is INamedTypeSymbol nested)
        {
            foreach (var nestedMember in Surface(nested))
                yield return nestedMember;
        }
        else if (IsVisible(member) && (member is IPropertySymbol or IEventSymbol or IFieldSymbol ||
            member is IMethodSymbol { MethodKind: MethodKind.Ordinary or MethodKind.Constructor or
                MethodKind.Destructor or MethodKind.UserDefinedOperator or MethodKind.Conversion }))
        {
            yield return member;
        }
    }
}

static AttributeData? Attribute(ISymbol symbol, string name) =>
    symbol.GetAttributes().FirstOrDefault(attribute => attribute.AttributeClass?.ToDisplayString() == name);

static bool IsHidden(ISymbol symbol)
{
    for (ISymbol? current = symbol; current != null; current = current.ContainingType)
    {
        if (Attribute(current, "System.ComponentModel.EditorBrowsableAttribute")
                ?.ConstructorArguments.FirstOrDefault().Value is 1)
            return true;
    }
    return false;
}

record MemberInfo(bool Hidden, string[] Parameters, string[] TypeParameters, bool HasReturn, string? Inherited, string? Obsolete);
